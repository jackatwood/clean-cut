#!/usr/bin/env python3
"""
Clean Cut - mute swear words in a movie using its subtitles.

Where the subtitles come from, in order:
  1. English text subtitles built into the movie.
  2. Subtitles made from the audio on this Mac with whisper.cpp.
The cleaned copy is saved next to the original as "<Movie Name> (cleaned).mkv".
It finds the swear words and silences every subtitle line that contains one. Which words
are muted, and which uses of God, Jesus and Christ are kept, is set on the app's Settings
page (saved in settings.json in Clean Cut's folder; see DEFAULT_SETTINGS).
Requires ffmpeg and ffprobe.

Usage:
    python mute_profanity_v3_fixed.py movie.mkv --list-tracks
    python mute_profanity_v3_fixed.py movie.mkv --audio-track 0 --subtitle-track 1
    python mute_profanity_v3_fixed.py movie.mkv               # picks English tracks for you
    python mute_profanity_v3_fixed.py movie.mkv --dry-run
    python mute_profanity_v3_fixed.py movie.mkv --add-words "frick,heck"
    python mute_profanity_v3_fixed.py movie.mkv --skip-words hell,god
    python mute_profanity_v3_fixed.py movie.mkv --word-only   # mute just the words, not whole lines
    python mute_profanity_v3_fixed.py movie.mkv --generate-subs  # make subtitles from the audio
    python mute_profanity_v3_fixed.py movie.mkv --srt movie.srt  # use this subtitle file exactly as it is

Track numbers are zero-based within their own type: audio track 0 is the first audio
stream, subtitle track 0 is the first subtitle stream (see --list-tracks).
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

# Subtitle timing only says roughly WHEN a word is spoken, so mute a bit early and a bit late.
LEAD_PAD = 0.60
TAIL_PAD = 0.50
CUE_SLACK = 0.40   # never reach more than this far outside the subtitle line's own time span
# By default the whole subtitle line is silenced, which never misses a word.
WHOLE_LINE = True
LINE_PAD = 0.25    # extra seconds of silence before and after a muted line


def _loose(word):
    """'fuck' -> f+u+c+k+  so stretched spellings like 'fuuuck' still match."""
    return "".join(re.escape(c) + "+" for c in word)


def _root(word):
    """Match the root anywhere inside a word, grabbing the whole token
    (motherfucker, bullshitter, dipshit, goddamnit, fuckin', ...)."""
    return r"\w*" + _loose(word) + r"\w*"


# Each rule has a name you can pass to --skip-words.
RULES = {
    # roots: caught inside any compound or variation
    "fuck": _root("fuck"),
    "shit": r"\w*s+h+i+t+(?!ake)\w*",   # but not "shiitake"
    # Avoid the well-known false positive in the place name "Scunthorpe".
    "cunt": r"\w*(?<!s)c+u+n+t+\w*",
    "bitch": _root("bitch"),
    "bastard": _root("bastard"),
    "whore": _root("whore"),
    "slut": _root("slut"),
    "damn": _root("damn"),
    "dammit": _root("damit"),      # dammit / damnit / damit
    "goddam": _root("goddam"),     # goddamn / goddammit / goddamit
    # whole-word rules (so "class", "assassin", "cocktail", "hello" are safe)
    "ass": r"\b(?:dumb|bad|jack|smart|kick|fat|hard|lazy|wise|half|tight|dead)?"
           r"a+s{2,}(?:es|holes?|hats?|wipes?|faces?)?\b",
    "arse": r"\ba+r+s+e+(?:holes?|s)?\b",
    "dick": r"\bd+i+c+k+(?:s|head|heads|face|ish)?\b",
    "cock": r"\bc+o+c+k+(?:s|sucker|suckers|sucking|head)?\b",
    "pussy": r"\bp+u+s+s+(?:y|ies)\b",
    "piss": r"\bp+i+s+s+\w*",
    "crap": r"\bc+r+a+p+(?:s|py|ped|ping|per)?\b",
    "hell": r"\bh+e+l+l+(?:s|a|uva|ish)?\b",
    "douche": r"\bdouch(?:e|es|ebag|ebags|ey)\b",
    "brit": r"\b(?:bollocks|bollocking|wank(?:er|ers|ing|ed)?|tosser|twats?|pricks?"
            r"|bugger(?:s|ed|ing)?)\b",
    "slurs": r"\bn+i+g{2,}(?:e+r+|a+h*)s?\b|\bf+a+g{2,}(?:o+t+|y)s?\b",
    # God, Jesus and Christ: muted or kept phrase by phrase (see RELIGIOUS_PHRASES)
    "god": r"\bgod\b",
    "jesus": r"\b(?:jesus|jeezus|jeez)\b",
    "christ": r"\bchrist\b",
    # already-censored spellings in subtitles: f**k, sh*t, b*tch, a**hole
    "obscured": r"(?<!\w)(?:f[*#@$%]+(?:k\w*|ing)|sh[*#@$%]+t\w*|b[*#@$%]+tch\w*"
                r"|a[*#@$%]{2}(?:hole)?)(?!\w)",
}

# Rules that are religious words. They're muted unless the phrase they're in is set to Keep
# (see RELIGIOUS_PHRASES and the Settings page).
HOLY_RULES = ("god", "jesus", "christ")

# Every way God, Jesus and Christ are commonly used. Each can be set to Keep or Mute in
# Settings; all are set to Mute at first. When a word is inside more than one phrase, the
# longest one decides. A word that isn't inside any of them follows "Any other use of ...".
# \s+ means "one or more spaces"; [\s,]+ also allows a comma.
_W = r"\s+"
_C = r"[\s,]+"
RELIGIOUS_PHRASES = [
    # (id, group, what it covers, example, pattern)
    ("god_bless", "God", "God bless", "God bless you", r"\bgod" + _W + r"bless(?:es|ed|ing)?\b"),
    ("thank_god", "God", "Thank God", "Thank God you're safe", r"\bthank" + _W + r"god\b"),
    ("pray_god", "God", "Pray to God", "I'll pray to God", r"\b(?:pray|prays|prayed|praying)" + _W + r"(?:to" + _W + r")?god\b"),
    ("praise_god", "God", "Praise God", "Praise God", r"\bprais(?:e|es|ed|ing)" + _W + r"god\b"),
    ("believe_god", "God", "Believe / trust / faith in God", "I believe in God", r"\b(?:trust|trusts|faith|believe|believes|believed|believing)" + _W + r"in" + _W + r"god\b"),
    ("in_god_we_trust", "God", "In God we trust", "In God we trust", r"\bin" + _W + r"god" + _W + r"we" + _W + r"trust\b"),
    ("god_is", "God", "God is / was / will / loves ...", "God is good", r"\bgod" + _W + r"(?:is|was|will|has|had|loves|loved|made|created|gave|gives|says|said|wants|sees|hears)\b"),
    ("god_willing", "God", "God willing", "We'll be home, God willing", r"\bgod" + _W + r"willing\b"),
    ("god_forbid", "God", "God forbid", "God forbid anything happens", r"\bgod" + _W + r"forbid\b"),
    ("god_knows", "God", "God knows", "God knows I tried", r"\bgod" + _W + r"knows\b"),
    ("god_help", "God", "God help us", "God help us all", r"\bgod" + _W + r"help" + _W + r"(?:us|me|you|him|her|them)\b"),
    ("gods_love", "God", "God's love / grace / word ...", "God's grace", r"\bgod'?s" + _W + r"(?:love|grace|word|will|plan|mercy|name|house|children|people|gift|blessing|creation|kingdom)\b"),
    ("son_of_god", "God", "Son of God / Word of God ...", "the Word of God", r"\b(?:word|son|house|love|grace|man|woman|people|kingdom|children|lamb|glory|will|presence|name)" + _W + r"of" + _W + r"god\b"),
    ("the_god", "God", "a God / the God / our God ...", "our God is with us", r"\b(?:a|the|our|your|their|his|her|one|no|false|true|almighty)" + _W + r"god\b"),
    ("god_of", "God", "God of ...", "the God of Abraham", r"\bgod" + _W + r"of\b"),
    ("oh_my_god", "God", "Oh my God / My God", "Oh my God!", r"\b(?:oh" + _C + r")?my" + _C + r"god\b"),
    ("for_gods_sake", "God", "For God's sake", "For God's sake, stop!", r"\bfor" + _W + r"god'?s" + _W + r"sake\b"),
    ("good_god", "God", "Good God", "Good God, look at that", r"\bgood" + _W + r"god\b"),
    ("god_almighty", "God", "God almighty", "God almighty!", r"\bgod" + _W + r"almighty\b"),
    ("swear_to_god", "God", "I swear to God", "I swear to God", r"\bswear" + _W + r"to" + _W + r"god\b"),
    ("dear_god", "God", "Dear God", "Dear God, no", r"\bdear" + _W + r"god\b"),
    ("other_god", "God", "Any other use of God", "God! / God, no", None),
    ("jesus_said", "Jesus", "Jesus said / loves / died ...", "Jesus loves you", r"\bjesus" + _W + r"(?:said|says|loves|loved|died|is|was|wept|saves|came|will)\b"),
    ("jesus_name", "Jesus", "In Jesus' name", "In Jesus' name, amen", r"\bin" + _W + r"jesus'?s?" + _W + r"name\b"),
    ("believe_jesus", "Jesus", "Believe / trust / faith in Jesus", "I trust in Jesus", r"\b(?:trust|faith|believe|believes|believed|believing)" + _W + r"in" + _W + r"jesus\b"),
    ("lord_jesus", "Jesus", "Lord Jesus / praise Jesus / follow Jesus ...", "Praise Jesus", r"\b(?:lord|praise|follow|follows|know|knows|pray" + _W + r"to)" + _W + r"jesus\b"),
    ("jesus_christ_is", "Jesus", "Jesus Christ is / our / died ...", "Jesus Christ is Lord", r"\bjesus" + _W + r"christ" + _W + r"(?:is|was|our|died|loves|has|will|the)\b"),
    ("jesus_christ", "Jesus", "Jesus Christ (said on its own)", "Jesus Christ, what a mess", r"\bjesus" + _W + r"christ\b"),
    ("jeez", "Jesus", "Jeez / Geez", "Jeez, that was close", r"\b(?:jeez|jeezus)\b"),
    ("other_jesus", "Jesus", "Any other use of Jesus", "Jesus! / Jesus, look at this", None),
    ("christ_is", "Christ", "Christ is / our / the Lord ...", "Christ is risen", r"\bchrist" + _W + r"(?:is|was|our|the" + _W + r"lord|died|jesus|child|has|will)\b"),
    ("body_of_christ", "Christ", "The Christ / in Christ / body of Christ", "the body of Christ", r"\b(?:the|in|of|body" + _W + r"of)" + _W + r"christ\b"),
    ("christs", "Christ", "Christ's", "Christ's love", r"\bchrist'?s\b"),
    ("believe_christ", "Christ", "Believe / trust / faith in Christ", "faith in Christ", r"\b(?:trust|faith|believe|believes|believed|believing)" + _W + r"in" + _W + r"christ\b"),
    ("christ_almighty", "Christ", "Christ almighty", "Christ almighty!", r"\bchrist" + _W + r"almighty\b"),
    ("other_christ", "Christ", "Any other use of Christ", "Christ! / Oh Christ", None),
]
_PHRASE_RES = [(pid, re.compile(rx, re.IGNORECASE)) for pid, _, _, _, rx in RELIGIOUS_PHRASES if rx]
_HOLY_RE = re.compile("|".join("(?:%s)" % RULES[n] for n in HOLY_RULES), re.IGNORECASE)
_DICK_NAME_RE = re.compile(r"Dick")   # capital D, rest lower case: a name (Dick Van Dyke, Moby Dick)


def _holy_word(word):
    w = word.lower()
    return "god" if w.startswith("god") else "christ" if w.startswith("christ") else "jesus"


class ProfanityFilter:
    """Finds swear words in a line of text. Works like a regular expression (finditer,
    search, sub). God, Jesus and Christ are muted or kept by phrase (religious: id -> "keep"
    or "mute"), and "Dick" with a capital D is left alone as a name when dick_name is on."""

    def __init__(self, pattern, check_holy, religious=None, dick_name=False):
        self.pattern = pattern
        self.check_holy = check_holy
        self.religious = religious or {}
        self.dick_name = dick_name

    def _kept(self, m, text, phrases):
        word = m.group(0)
        if self.dick_name and _DICK_NAME_RE.fullmatch(word) and not text.isupper():
            return True
        if not self.check_holy or not _HOLY_RE.fullmatch(word):
            return False
        inside = [(b - a, pid) for pid, a, b in phrases if a <= m.start() and m.end() <= b]
        pid = max(inside)[1] if inside else "other_" + _holy_word(word)
        return self.religious.get(pid, "mute") == "keep"

    def finditer(self, text):
        phrases = []
        if self.check_holy:
            for pid, rx in _PHRASE_RES:
                phrases += [(pid,) + p.span() for p in rx.finditer(text)]
        return [m for m in self.pattern.finditer(text) if not self._kept(m, text, phrases)]

    def search(self, text):
        found = self.finditer(text)
        return found[0] if found else None

    def sub(self, repl, text):
        out, last = [], 0
        for m in self.finditer(text):
            out.append(text[last:m.start()])
            out.append(repl)
            last = m.end()
        out.append(text[last:])
        return "".join(out)


TIME_RE = re.compile(
    r"(?:(\d+):)?(\d+):(\d+)[,.](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[,.](\d+)"
)


def say(msg):
    print(msg, flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def to_seconds(h, m, s, ms):
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json",
               "-show_streams", path]).stdout
    return json.loads(out)["streams"]


def media_duration(path):
    """Return container duration in seconds, or None if unavailable."""
    out = run(["ffprobe", "-v", "error", "-show_format",
               "-print_format", "json", path]).stdout
    value = json.loads(out).get("format", {}).get("duration")
    try:
        duration = float(value)
        return duration if duration > 0 else None
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Listing the tracks inside the file
# --------------------------------------------------------------------------
IMAGE_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub",
                    "dvb_teletext", "pgssub", "vobsub"}
_EN_CODES = {"en", "eng", "en-us", "en-gb", "en-ca", "en-au", "en-nz"}
_UNKNOWN_LANG = ("", "und", "unk", "unknown", "mis", "zxx")

LANGUAGES = {
    "eng": "English", "en": "English", "spa": "Spanish", "es": "Spanish",
    "fre": "French", "fra": "French", "fr": "French", "ger": "German", "deu": "German",
    "de": "German", "ita": "Italian", "it": "Italian", "por": "Portuguese",
    "pt": "Portuguese", "rus": "Russian", "ru": "Russian", "jpn": "Japanese",
    "ja": "Japanese", "chi": "Chinese", "zho": "Chinese", "zh": "Chinese",
    "kor": "Korean", "ko": "Korean", "ara": "Arabic", "hin": "Hindi", "dut": "Dutch",
    "nld": "Dutch", "swe": "Swedish", "nor": "Norwegian", "dan": "Danish",
    "fin": "Finnish", "pol": "Polish", "tur": "Turkish", "heb": "Hebrew",
    "gre": "Greek", "ell": "Greek", "cze": "Czech", "ces": "Czech", "hun": "Hungarian",
    "tha": "Thai", "vie": "Vietnamese", "ind": "Indonesian",
}
AUDIO_CODECS = {
    "ac3": "Dolby Digital", "eac3": "Dolby Digital Plus", "dts": "DTS",
    "truehd": "Dolby TrueHD", "aac": "AAC", "mp3": "MP3", "flac": "FLAC",
    "opus": "Opus", "vorbis": "Vorbis", "alac": "ALAC",
}
SUB_CODECS = {
    "subrip": "SRT", "srt": "SRT", "ass": "ASS", "ssa": "SSA", "webvtt": "WebVTT",
    "mov_text": "MP4 text", "text": "Text", "hdmv_pgs_subtitle": "PGS",
    "dvd_subtitle": "VobSub", "dvb_subtitle": "DVB", "xsub": "XSUB",
    "dvb_teletext": "Teletext",
}
CHANNELS = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}


def language_name(code):
    code = (code or "").strip().lower()
    if code in _UNKNOWN_LANG:
        return "Unknown language"
    return LANGUAGES.get(code.split("-")[0], code.upper())


def iso3(code):
    """Three-letter language tag that the MP4 muxer accepts."""
    base = (code or "").strip().lower().split("-")[0]
    if base in ("en", "eng"):
        return "eng"
    if len(base) == 3 and base.isalpha() and base not in _UNKNOWN_LANG:
        return base
    return "und"


def _describe(stream, index, kind):
    tags = stream.get("tags") or {}
    lang = str(tags.get("language", "")).strip().lower().replace("_", "-")
    title = str(tags.get("title", "")).strip()
    low = title.lower()
    disp = stream.get("disposition") or {}
    codec = str(stream.get("codec_name", "unknown"))

    english = (lang in _EN_CODES or lang.startswith("en-")
               or bool(re.search(r"\benglish\b|\beng\b", low)))
    forced = bool(disp.get("forced")) or "forced" in low
    commentary = "commentary" in low or "comment" in low
    described = ("audio description" in low or "descriptive" in low
                 or "visually impaired" in low or bool(disp.get("visual_impaired")))
    sdh = bool(disp.get("hearing_impaired")) or "sdh" in low or "hearing" in low
    is_default = bool(disp.get("default"))

    parts = [language_name(lang)]
    usable = True
    if kind == "audio":
        name = AUDIO_CODECS.get(codec, codec.upper())
        if codec == "dts" and stream.get("profile"):
            name = str(stream["profile"])
        parts.append(name)
        channels = stream.get("channels")
        if channels:
            parts.append(CHANNELS.get(channels, "%s ch" % channels))
    else:
        parts.append(SUB_CODECS.get(codec, codec))
        if codec in IMAGE_SUB_CODECS:
            usable = False
    if title:
        parts.append('"%s"' % title)
    if is_default:
        parts.append("default")
    if forced:
        parts.append("forced")
    if sdh:
        parts.append("SDH")
    if commentary:
        parts.append("commentary")
    if described:
        parts.append("audio description")
    if not usable:
        parts.append("picture-based, can't be read")
    return {
        "index": index, "label": "%d. %s" % (index + 1, " \u00b7 ".join(parts)),
        "lang": lang, "title": title, "codec": codec, "english": english,
        "default": is_default, "forced": forced, "commentary": commentary,
        "described": described, "sdh": sdh, "usable": usable,
    }


def list_tracks(streams):
    """Return (audio_tracks, subtitle_tracks); each is a list of dicts with a zero-based
    'index' within its own type and a human-readable 'label'."""
    audio, subs = [], []
    for stream in streams:
        kind = stream.get("codec_type")
        if kind == "audio":
            audio.append(_describe(stream, len(audio), "audio"))
        elif kind == "subtitle":
            subs.append(_describe(stream, len(subs), "subtitle"))
    return audio, subs


def suggest_audio(audio):
    """Best starting guess: English, not commentary, marked default. Return its index."""
    if not audio:
        return None
    best = min(audio, key=lambda t: (not t["english"], t["commentary"] or t["described"],
                                     not t["default"], t["index"]))
    return best["index"]


def suggest_subtitle(subs):
    """Best starting guess among readable text tracks: English, full (not forced-only)."""
    usable = [t for t in subs if t["usable"]]
    if not usable:
        return None
    best = min(usable, key=lambda t: (not t["english"], t["forced"], t["commentary"],
                                      t["sdh"], not t["default"], t["index"]))
    return best["index"]


# --------------------------------------------------------------------------
# Subtitles
# --------------------------------------------------------------------------
def english_track(subs):
    """The best English text subtitle track inside the movie, or None."""
    usable = [t for t in subs if t["usable"] and t["english"]]
    if not usable:
        return None
    return min(usable, key=lambda t: (t["forced"], t["commentary"], t["sdh"],
                                      not t["default"], t["index"]))["index"]


def extract_srt(video, sub_index, dest):
    run(["ffmpeg", "-y", "-v", "error", "-i", video,
         "-map", "0:s:%d" % sub_index, "-c:s", "srt", dest])


# --------------------------------------------------------------------------
# Making subtitles from the audio (for movies with no text subtitles)
# Uses whisper.cpp (brew install whisper-cpp), which runs on this Mac. The speech
# model is downloaded once (about 490 MB) and kept in Clean Cut's folder.
# --------------------------------------------------------------------------
CLEANCUT_HOME = os.path.expanduser(os.environ.get("MOVIE_MUTER_HOME")
                                   or "~/Library/Application Support/CleanCut")
WHISPER_MODEL = "ggml-small.en.bin"
WHISPER_MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/" + WHISPER_MODEL
WHISPER_MISSING = ("Making subtitles needs whisper.cpp. Open Terminal and run:  "
                   "brew install whisper-cpp")


def find_whisper():
    for p in (shutil.which("whisper-cli"), "/opt/homebrew/bin/whisper-cli", "/usr/local/bin/whisper-cli"):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def generated_srt_path(video):
    """Where subtitles made for this movie are kept, so they're only made once."""
    st = os.stat(video)
    key = hashlib.sha1(("%s|%d|%d" % (os.path.abspath(video), st.st_size, int(st.st_mtime))).encode()).hexdigest()[:16]
    return os.path.join(CLEANCUT_HOME, "generated_subs", key + ".srt")


def ensure_whisper_model(progress=None):
    folder = os.path.join(CLEANCUT_HOME, "models")
    path = os.path.join(folder, WHISPER_MODEL)
    if os.path.isfile(path) and os.path.getsize(path) > 100 * 1024 * 1024:
        return path
    os.makedirs(folder, exist_ok=True)
    part = path + ".part"
    req = urllib.request.Request(WHISPER_MODEL_URL, headers={"User-Agent": "CleanCut"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            total, got = int(r.headers.get("Content-Length") or 0), 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if progress and total:
                    progress("download", 100.0 * got / total)
    except Exception as exc:
        try:
            os.remove(part)
        except OSError:
            pass
        raise RuntimeError("Couldn't download the speech model. Check your internet connection "
                           "and try again. (%s)" % exc)
    os.replace(part, path)
    return path


def generate_srt(video, audio_index, dest, progress=None, on_proc=None):
    """Listen to one audio track and write English subtitles to dest (an .srt file).
    progress(step, percent) is called with step "download", "audio" or "transcribe".
    on_proc(process) receives the whisper process so it can be stopped."""
    whisper = find_whisper()
    if not whisper:
        raise RuntimeError(WHISPER_MISSING)
    model = ensure_whisper_model(progress)
    with tempfile.TemporaryDirectory() as tmp:
        wav = os.path.join(tmp, "audio.wav")
        if progress:
            progress("audio", 0.0)
        run(["ffmpeg", "-y", "-v", "error", "-i", video, "-map", "0:a:%d" % audio_index,
             "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav])
        base = os.path.join(tmp, "subs")
        cmd = [whisper, "-m", model, "-f", wav, "-l", "en", "-osrt", "-of", base,
               "-ml", "42", "-sow", "-pp"]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, errors="replace",
                                start_new_session=True)
        if on_proc:
            on_proc(proc)
        tail = []
        for line in proc.stderr:
            m = re.search(r"progress\s*=\s*(\d+)%", line)
            if m:
                if progress:
                    progress("transcribe", float(m.group(1)))
            elif line.strip():
                tail = (tail + [line.strip()])[-6:]
        if proc.wait() != 0 or not os.path.isfile(base + ".srt"):
            raise RuntimeError("whisper.cpp couldn't make subtitles:\n" + "\n".join(tail))
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        shutil.copyfile(base + ".srt", dest)
    return dest


# --------------------------------------------------------------------------
# Naming the cleaned movie: "<Movie Name> (cleaned).mkv"
# The name comes from the file name, checked against IMDb's title search so it's the
# movie's official name ("the.prestige.2006.1080p.mp4" -> "The Prestige").
# --------------------------------------------------------------------------
def guess_title(video):
    """Movie name and year from the file name, e.g. 'The.Prestige.2006.1080p.mp4'."""
    name = os.path.splitext(os.path.basename(video))[0]
    name = re.sub(r"\.clean$", "", name, flags=re.I)
    name = re.sub(r"[._]+", " ", name)
    year = None
    m = re.search(r"[\(\[ ]((?:19|20)\d\d)(?:[\)\] ]|$)", " " + name)
    if m:
        year = int(m.group(1))
        name = name[:max(0, m.start() - 1)]
    name = re.split(r"\b(?:1080p|2160p|720p|480p|4k|bluray|blu ray|brrip|bdrip|web ?dl|webrip|"
                    r"hdrip|dvdrip|x264|x265|h264|hevc|remux|extended|unrated)\b", name, flags=re.I)[0]
    return re.sub(r"[\s\-\[\(]+$", "", name).strip(), year


def official_title(video):
    import difflib
    import urllib.parse
    title, year = guess_title(video)
    if not title:
        return os.path.splitext(os.path.basename(video))[0]
    fallback = title if not title.islower() else title.title()

    def norm(t):
        return re.sub(r"[^a-z0-9]+", " ", t.lower().replace("&", "and")).strip()
    query = title + (" %d" % year if year else "")
    url = ("https://v3.sg.media-imdb.com/suggestion/x/%s.json"
           % urllib.parse.quote(query.lower().strip()))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "CleanCut"}),
                                    timeout=8) as r:
            results = json.loads(r.read().decode("utf-8")).get("d") or []
    except Exception:
        return fallback
    for item in results:
        name = item.get("l") or ""
        if item.get("qid") not in ("movie", "tvMovie", "video", "tvSpecial", "short"):
            continue
        if year and item.get("y") and abs(int(item["y"]) - year) > 1:
            continue
        a, b = norm(name), norm(title)
        if not a:
            continue
        close = difflib.SequenceMatcher(None, a, b).ratio() >= 0.8
        if close or re.sub(r"^the ", "", a) == re.sub(r"^the ", "", b):
            return name
    return fallback


def cleaned_output_path(video, title=None, ext="mkv"):
    title = title or official_title(video)
    safe = re.sub(r"\s*:\s*", " - ", title)
    safe = re.sub(r'[/\\?%*|"<>\x00-\x1f]', "", safe).strip(" .") or "Movie"
    return os.path.join(os.path.dirname(os.path.abspath(video)), safe + " (cleaned)." + ext)


def parse_srt(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        blocks = re.split(r"\n\s*\n", f.read().replace("\r\n", "\n"))
    cues = []
    for block in blocks:
        lines = block.strip().split("\n")
        for i, line in enumerate(lines):
            m = TIME_RE.search(line)
            if m:
                start = to_seconds(*m.group(1, 2, 3, 4))
                end = to_seconds(*m.group(5, 6, 7, 8))
                text = " ".join(l.strip() for l in lines[i + 1:]).strip()
                text = re.sub(r"<[^>]+>|\{[^}]*\}", "", text)  # strip tags / ASS overrides
                cues.append((start, end, text))
                break
    return cues


def _whole_word(words):
    escaped = sorted((re.escape(w) for w in words), key=len, reverse=True)
    return (r"\b(?:" + "|".join(escaped) + r")(?:s|ed|in'?|ing|er|ers)?\b")


# --------------------------------------------------------------------------
# Settings (the app's Settings page writes these; the command line reads them too)
# --------------------------------------------------------------------------
# What each word rule covers, for the Settings page. God, Jesus and Christ are set phrase
# by phrase instead (RELIGIOUS_PHRASES).
WORD_LABELS = [
    ("fuck", "fuck", "and every form: motherfucker, fucking ..."),
    ("shit", "shit", "bullshit, shitty, dipshit ..."),
    ("cunt", "cunt", ""),
    ("bitch", "bitch", "bitchy, sons of bitches ..."),
    ("bastard", "bastard", ""),
    ("whore", "whore", ""),
    ("slut", "slut", ""),
    ("slurs", "racial and gay slurs", "the n-word, f-word slur"),
    ("dick", "dick", "dickhead ..."),
    ("cock", "cock", "cocksucker ..."),
    ("pussy", "pussy", ""),
    ("ass", "ass", "asshole, jackass, dumbass ..."),
    ("arse", "arse", "arsehole"),
    ("brit", "British swear words", "bollocks, wanker, tosser, twat, prick, bugger"),
    ("douche", "douche", "douchebag"),
    ("goddam", "goddamn", "goddammit"),
    ("damn", "damn", "damned, damnit ..."),
    ("dammit", "dammit", ""),
    ("hell", "hell", "what the hell, go to hell"),
    ("crap", "crap", "crappy"),
    ("piss", "piss", "pissed, pissing ..."),
    ("obscured", "already-starred spellings", "f**k, sh*t, b*tch in the subtitles"),
]
DEFAULT_SETTINGS = {
    "words": {rule: "mute" for rule, _, _ in WORD_LABELS},   # rule -> "mute" or "allow"
    "religious": {pid: "mute" for pid, _, _, _, _ in RELIGIOUS_PHRASES},  # -> "mute"/"keep"
    "dick_name": True,          # leave "Dick" (capital D) alone: it's a name
    "extra_words": [],          # more words to mute
    "whole_line": True,         # mute the whole subtitle line (False: just the word)
    "line_pad": LINE_PAD,       # extra seconds of silence around a muted line
    "format": "mkv",            # saved file: "mkv" or "mp4"
    "keep_original_subs": False,  # also copy the movie's own subtitle tracks
}


def settings_path():
    return os.path.join(CLEANCUT_HOME, "settings.json")


def clean_settings(data):
    """Defaults, overlaid with whatever valid values data has."""
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    if not isinstance(data, dict):
        return out
    for key, choices in (("words", ("mute", "allow")), ("religious", ("mute", "keep"))):
        given = data.get(key)
        if isinstance(given, dict):
            for k, v in given.items():
                if k in out[key] and v in choices:
                    out[key][k] = v
    for key in ("dick_name", "whole_line", "keep_original_subs"):
        if isinstance(data.get(key), bool):
            out[key] = data[key]
    words = data.get("extra_words")
    if isinstance(words, str):
        words = words.split(",")
    if isinstance(words, list):
        out["extra_words"] = sorted({str(w).strip().lower() for w in words if str(w).strip()})[:500]
    try:
        out["line_pad"] = min(2.0, max(0.0, round(float(data.get("line_pad", LINE_PAD)), 2)))
    except (TypeError, ValueError):
        pass
    if data.get("format") in ("mkv", "mp4"):
        out["format"] = data["format"]
    return out


def load_settings(path=None):
    try:
        with open(path or settings_path(), encoding="utf-8") as f:
            return clean_settings(json.load(f))
    except (OSError, ValueError):
        return clean_settings({})


def save_settings(data, path=None):
    data = clean_settings(data)
    path = path or settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)
    return data


def build_pattern(words=None, add=(), skip=(), settings=None):
    """words: custom list that REPLACES the built-in filter (from --words).
    add: extra words on top. skip: built-in rule names to switch off.
    settings: from load_settings() (read from disk if not given)."""
    settings = settings or load_settings()
    skip = set(skip) | {r for r, v in settings["words"].items() if v == "allow"}
    add = list(add) + settings["extra_words"]
    parts = []
    if words:
        parts.append(_whole_word(words))
    else:
        parts += [r for name, r in RULES.items() if name not in skip]
    if add:
        parts.append(_whole_word(add))
    if not parts:
        sys.exit("The filter is empty: nothing to mute.")
    compiled = re.compile("|".join("(?:%s)" % p for p in parts), re.IGNORECASE)
    check_holy = not words and any(n not in skip for n in HOLY_RULES)
    return ProfanityFilter(compiled, check_holy, settings["religious"],
                           settings["dick_name"] and "dick" not in skip)


def censor(text, pattern):
    """Replace each swear word with asterisks, keeping the rest of the line."""
    return pattern.sub("****", text)


# Things in a subtitle line that aren't spoken, so they shouldn't count toward timing.
_NON_SPEECH_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|[\u266a\u266b]+|^[A-Z][A-Z0-9 .'\-]{1,24}:\s*")


def _spoken(text):
    return re.sub(r"\s+", " ", _NON_SPEECH_RE.sub(" ", text)).strip()


def cue_hits(start, end, text, pattern, lead_pad=LEAD_PAD, tail_pad=TAIL_PAD,
             whole_line=WHOLE_LINE, line_pad=LINE_PAD):
    """Return (mute_start, mute_end, word) for the swear words in one subtitle line.

    whole_line (the default): silence the entire time the line is on screen, plus LINE_PAD
    on each side, and return one entry for the line. Otherwise the moment each word is
    spoken is estimated from where it sits in the line, then padded on both sides.
    """
    spoken = _spoken(text)
    matches = list(pattern.finditer(spoken))
    if not matches:   # e.g. the swear word was inside (parentheses): fall back to the raw text
        spoken = re.sub(r"\s+", " ", text).strip()
        matches = list(pattern.finditer(spoken))
    if not matches:
        return []
    if whole_line:
        words = ", ".join(m.group(0) for m in matches)
        return [(max(0.0, start - line_pad), end + line_pad, words)]
    total = max(1, len(spoken))
    length = max(0.1, end - start)
    lo, hi = max(0.0, start - CUE_SLACK), end + CUE_SLACK
    hits = []
    for m in matches:
        word_start = start + length * m.start() / total
        word_end = start + length * m.end() / total
        a = max(lo, word_start - lead_pad)
        b = min(hi, word_end + tail_pad)
        if b <= a:
            a, b = max(0.0, word_start - lead_pad), word_end + tail_pad
        hits.append((a, b, m.group(0)))
    return hits


def find_hits(cues, pattern, lead_pad=LEAD_PAD, tail_pad=TAIL_PAD, whole_line=WHOLE_LINE,
              line_pad=LINE_PAD):
    hits = []
    for start, end, text in cues:
        hits += cue_hits(start, end, text, pattern, lead_pad, tail_pad, whole_line, line_pad)
    return sorted(hits)


def fmt_ts(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    sec, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, sec, ms)


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, (a, b, text) in enumerate(cues, 1):
            f.write("%d\n%s --> %s\n%s\n\n" % (i, fmt_ts(a), fmt_ts(b), text))


def merge(intervals):
    merged = []
    for s, e in sorted(intervals):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?", help="input movie file")
    ap.add_argument("-o", "--output", help='output file (default: "<Movie Name> (cleaned).mkv" next to the movie)')
    ap.add_argument("--list-tracks", action="store_true",
                    help="show the audio and subtitle tracks in the file and exit")
    ap.add_argument("--audio-track", type=int, default=None,
                    help="audio track to clean (zero-based; default: best English track)")
    ap.add_argument("--subtitle-track", type=int, default=None,
                    help="subtitle track to read swear words from (zero-based; default: best English track)")
    ap.add_argument("--pad", type=float, default=None,
                    help="set the same padding before and after each muted word")
    ap.add_argument("--lead-pad", type=float, default=LEAD_PAD,
                    help="seconds to begin muting before each word's estimated time (default %.2f)" % LEAD_PAD)
    ap.add_argument("--tail-pad", type=float, default=TAIL_PAD,
                    help="seconds to keep muting after each word's estimated time (default %.2f)" % TAIL_PAD)
    ap.add_argument("--srt", help="read swear words from this subtitle file instead of a built-in track")
    ap.add_argument("--settings", metavar="FILE",
                    help="settings file to use (default: the one the app's Settings page saves)")
    ap.add_argument("--generate-subs", action="store_true",
                    help="make English subtitles from the audio (for movies with no text subtitles)")
    ap.add_argument("--word-only", action="store_true",
                    help="mute around each swear word's estimated time instead of the whole subtitle line")
    ap.add_argument("--words", help="text file of words to mute, one per line (REPLACES built-in filter)")
    ap.add_argument("--add-words", help="extra words to mute on top of the built-in filter, comma separated")
    ap.add_argument("--skip-words", help="built-in filter rules to switch off, comma separated. Rules: " + ", ".join(RULES))
    ap.add_argument("--reencode", action="store_true",
                    help="re-encode video to H.264 for max compatibility (slower)")
    ap.add_argument("--keep-subs", action="store_true",
                    help="also keep the original subtitle tracks (they may show uncensored words)")
    ap.add_argument("--dry-run", action="store_true",
                    help="list matches and exit without encoding")
    args = ap.parse_args()

    if not args.input:
            return
    if not args.input:
        ap.error("give a movie file")
    if not os.path.isfile(args.input):
        sys.exit("File not found: %s" % args.input)
    if args.pad is not None:
        if args.pad < 0:
            sys.exit("--pad must be zero or greater.")
        args.lead_pad = args.tail_pad = args.pad
    if args.lead_pad < 0 or args.tail_pad < 0:
        sys.exit("--lead-pad and --tail-pad must be zero or greater.")

    words_override = None
    if args.words:
        with open(args.words, encoding="utf-8") as f:
            words_override = [w.strip() for w in f if w.strip()]
    add = [w.strip() for w in (args.add_words or "").split(",") if w.strip()]
    skip = {w.strip().lower() for w in (args.skip_words or "").split(",") if w.strip()}
    unknown = skip - set(RULES)
    if unknown:
        sys.exit("Unknown --skip-words rule(s): %s\nValid rules: %s" % (", ".join(sorted(unknown)), ", ".join(RULES)))
    settings = load_settings(args.settings)
    pattern = build_pattern(words_override, add, skip, settings)
    args.keep_subs = args.keep_subs or settings["keep_original_subs"]

    say("STAGE: Inspecting movie streams")
    try:
        streams = probe(args.input)
    except subprocess.CalledProcessError as exc:
        sys.exit("Couldn't read that file: %s" % (exc.stderr or exc).__str__().strip()[-300:])
    audio, subs = list_tracks(streams)

    if args.list_tracks:
        say("Audio tracks:")
        for t in audio:
            say("  --audio-track %d     %s" % (t["index"], t["label"]))
        say("Subtitle tracks:")
        for t in subs:
            say("  --subtitle-track %d  %s" % (t["index"], t["label"]))
        return

    if not audio:
        sys.exit("No audio tracks found in this file.")
    audio_index = args.audio_track if args.audio_track is not None else suggest_audio(audio)
    if not 0 <= audio_index < len(audio):
        sys.exit("--audio-track must be between 0 and %d." % (len(audio) - 1))
    def show(step, pct):
        if step == "download" and int(pct) // 10 != show.last:
            show.last = int(pct) // 10
            say("Downloading the speech model (one time only): %d%%" % pct)
        elif step == "transcribe":
            say("Making subtitles: %d%%" % pct)
    show.last = -1

    def make_from_audio():
        path = generated_srt_path(args.input)
        if not os.path.isfile(path):
            say("STAGE: Making subtitles from the audio")
            generate_srt(args.input, audio_index, path, show)
        return path

    english = english_track(subs)
    sub_index = None
    if args.srt:
        pass
    elif args.generate_subs:
        try:
            args.srt = make_from_audio()
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            sys.exit(str(exc))
    elif args.subtitle_track is not None:
        sub_index = args.subtitle_track
        if not 0 <= sub_index < len(subs):
            sys.exit("--subtitle-track must be between 0 and %d." % (len(subs) - 1))
        if not subs[sub_index]["usable"]:
            sys.exit("Subtitle track %d is picture-based and can't be read as text. Pick another." % sub_index)
    else:
        # 1st: English text subtitles inside the movie. 2nd: make them from the audio.
        tried = []
        if english is not None:
            sub_index = english
        else:
            tried.append("Built in: " + ("this movie has no subtitles built in." if not subs else
                         "no English text subtitles (picture subtitles can't be read as text)."))
        if sub_index is None and not args.srt:
            if find_whisper():
                try:
                    args.srt = make_from_audio()
                except (RuntimeError, subprocess.CalledProcessError) as exc:
                    sys.exit("\n".join(tried + ["From the audio: %s" % exc]))
            else:
                sys.exit("\n".join(tried + ["From the audio: " + WHISPER_MISSING]))
    say("Using audio track %d: %s" % (audio_index, audio[audio_index]["label"]))
    if sub_index is None:
        say("Using subtitles from %s" % args.srt)
    else:
        say("Using subtitle track %d: %s" % (sub_index, subs[sub_index]["label"]))

    duration = media_duration(args.input)
    with tempfile.TemporaryDirectory() as tmp:
        say("STAGE: Reading the subtitle track")
        srt_in = args.srt or os.path.join(tmp, "chosen_subs.srt")
        try:
            if sub_index is not None:
                extract_srt(args.input, sub_index, srt_in)
            full_cues = parse_srt(srt_in)
        except subprocess.CalledProcessError as exc:
            sys.exit("Couldn't read subtitle track %d as text: %s" % (sub_index, (exc.stderr or "").strip()[-300:]))
        except OSError as exc:
            sys.exit("Couldn't read the subtitle file: %s" % exc)
        if not full_cues:
            sys.exit("The subtitles have no readable lines.")

        say("STAGE: Finding swear words")
        hits = find_hits(full_cues, pattern, args.lead_pad, args.tail_pad,
                         whole_line=settings["whole_line"] and not args.word_only,
                         line_pad=settings["line_pad"])
        say("%d subtitle lines scanned; %d mute event(s) prepared." % (len(full_cues), len(hits)))
        for start, end, token in hits:
            say("  %9.2f -> %9.2f  %s" % (start, end, token))

        if args.dry_run or not hits:
            if not hits:
                say("Nothing to mute. Squeaky clean already.")
            return

        intervals = merge([(start, end) for start, end, _ in hits])
        mute = ",".join(
            "volume=0:enable='between(t,%.3f,%.3f)'" % (start, end) for start, end in intervals
        )
        graph = "[0:a:%d]%s[a0]" % (audio_index, mute)
        graph_file = os.path.join(tmp, "filter.txt")
        with open(graph_file, "w", encoding="utf-8") as f:
            f.write(graph)

        say("STAGE: Preparing subtitle tracks")
        full_srt = os.path.join(tmp, "full_movie_clean_subs.srt")
        write_srt([(a, b, censor(text, pattern)) for a, b, text in full_cues], full_srt)

        # Safety track: ONLY the lines that contain a swear word, with the word starred out
        # and the rest of the line intact.
        safety_cues = []
        seen = set()
        for a, b, text in full_cues:
            if not pattern.search(text):
                continue
            cue = (round(a, 2), round(b, 2), censor(text, pattern))
            if cue not in seen:
                seen.add(cue)
                safety_cues.append((a, b, cue[2]))
        context_srt = os.path.join(tmp, "profanity_only_safety_subs.srt")
        write_srt(safety_cues, context_srt)
        say("Safety subtitle track will contain %d line(s) with swear words; each keeps its "
            "surrounding words and stars out the swear word." % len(safety_cues))

        lang_name = subs[sub_index]["lang"] if sub_index is not None else "eng"
        full_title = "Full Movie"
        lang_tag = iso3(lang_name)

        output = args.output or cleaned_output_path(args.input, ext=settings["format"])
        if os.path.abspath(output) == os.path.abspath(args.input):
            sys.exit("The cleaned copy would replace the original. Pick another name with -o.")
        is_mp4 = output.lower().endswith((".mp4", ".m4v", ".mov"))
        cmd = ["ffmpeg", "-y", "-i", args.input, "-i", full_srt, "-i", context_srt,
               "-filter_complex_script", graph_file, "-map", "0:v?", "-map", "[a0]",
               "-map", "1:0", "-map", "2:0"]
        if args.keep_subs:
            if is_mp4:   # MP4 can only hold text subtitles
                for t in subs:
                    if t["usable"]:
                        cmd += ["-map", "0:s:%d" % t["index"]]
            else:
                cmd += ["-map", "0:s?"]
        if not is_mp4:
            cmd += ["-map", "0:t?"]
        if is_mp4:
            cmd += ["-c:s", "mov_text"]
        else:   # MKV: our two tracks as SRT; any kept original subtitles are copied as they are
            cmd += ["-c:s", "copy", "-c:s:0", "srt", "-c:s:1", "srt"]
        cmd += [
                "-metadata:s:s:0", "title=" + full_title,
                "-metadata:s:s:0", "handler_name=" + full_title,
                "-metadata:s:s:0", "language=" + lang_tag, "-disposition:s:0", "default",
                "-metadata:s:s:1", "title=Mute Context",
                "-metadata:s:s:1", "handler_name=Mute Context",
                "-metadata:s:s:1", "language=" + lang_tag, "-disposition:s:1", "0"]
        vcodec = (["-c:v", "libx264", "-crf", "18", "-preset", "medium",
                   "-pix_fmt", "yuv420p"] if args.reencode else ["-c:v", "copy"])
        cmd += vcodec + ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", "192k",
                         "-ar", "48000", "-ac", "2", "-map_metadata", "0", "-map_chapters", "0",
                         "-metadata", "title=" + os.path.splitext(os.path.basename(output))[0]]
        if duration is not None:
            cmd += ["-t", "%.3f" % duration]
        # ffmpeg progress is parsed by the UI to show movie-time progress and ETA.
        cmd += ["-stats", output]

        say("STAGE: Exporting cleaned movie and subtitle tracks")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, bufsize=1)
            for line in proc.stdout:
                line = line.strip()
                if line:
                    say(line)
            rc = proc.wait()
            if rc:
                raise subprocess.CalledProcessError(rc, cmd)
        except subprocess.CalledProcessError:
            try:
                if os.path.exists(output):
                    os.remove(output)
            except OSError:
                pass
            raise
        say("STAGE: Verifying finished export")
        verify = probe(output)
        actual_subs = [x for x in verify if x.get("codec_type") == "subtitle"]
        if len(actual_subs) < 2:
            raise RuntimeError("Export finished but verification found fewer than two subtitle tracks.")
        say("Done. The new file has two subtitle tracks: Full Movie and Mute Context.")


if __name__ == "__main__":
    main()
