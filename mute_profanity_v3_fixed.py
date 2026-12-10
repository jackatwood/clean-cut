#!/usr/bin/env python3
"""
Clean Cut - mute swear words in a movie using its subtitles.

Where the subtitles come from, in order:
  1. The internet (OpenSubtitles.com, with your free API key), checked against the movie's
     sound and lined up so the timing fits this exact file.
  2. English text subtitles already built into the movie.
  3. Subtitles made from the audio on this Mac with whisper.cpp.
It finds the swear words and silences every subtitle line that contains one. God, Jesus
and Christ are muted only when used as swear words ("Oh my God!"), not when used
respectfully ("God bless you"); see KEEP_PHRASES.
Requires ffmpeg and ffprobe.

Usage:
    python mute_profanity_v3_fixed.py movie.mkv --list-tracks
    python mute_profanity_v3_fixed.py movie.mkv --audio-track 0 --subtitle-track 1
    python mute_profanity_v3_fixed.py movie.mkv               # picks English tracks for you
    python mute_profanity_v3_fixed.py movie.mkv --dry-run
    python mute_profanity_v3_fixed.py movie.mkv --add-words "frick,heck"
    python mute_profanity_v3_fixed.py movie.mkv --skip-words hell,god
    python mute_profanity_v3_fixed.py movie.mkv --word-only   # mute just the words, not whole lines
    python mute_profanity_v3_fixed.py --opensubtitles-key YOURKEY   # save your key once
    python mute_profanity_v3_fixed.py movie.mkv --no-online      # skip the internet
    python mute_profanity_v3_fixed.py movie.mkv --generate-subs  # make subtitles from the audio
    python mute_profanity_v3_fixed.py movie.mkv --srt movie.srt  # use a subtitle file instead of a built-in track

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
import urllib.error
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
    # God, Jesus and Christ: muted, unless the line uses them respectfully (see KEEP_PHRASES)
    "god": r"\bgod\b",
    "jesus": r"\b(?:jesus|jeezus|jeez)\b",
    "christ": r"\bchrist\b",
    # already-censored spellings in subtitles: f**k, sh*t, b*tch, a**hole
    "obscured": r"(?<!\w)(?:f[*#@$%]+(?:k\w*|ing)|sh[*#@$%]+t\w*|b[*#@$%]+tch\w*"
                r"|a[*#@$%]{2}(?:hole)?)(?!\w)",
}

# Rules that are muted only when used as a swear word.
HOLY_RULES = ("god", "jesus", "christ")

# Respectful uses of God, Jesus and Christ. When one of these phrases contains the word,
# the word is NOT muted. Any use not covered here (like "Oh my God" or "Jesus!") is muted.
# To keep another phrase, add a line here. \s+ means "one or more spaces".
_W = r"\s+"
KEEP_PHRASES = [
    # God
    r"\bgod" + _W + r"bless(?:es|ed|ing)?\b",                    # God bless you
    r"\b(?:pray|prays|prayed|praying)" + _W + r"(?:to" + _W + r")?god\b",
    r"\bprais(?:e|es|ed|ing)" + _W + r"god\b",
    r"\b(?:trust|trusts|faith|believe|believes|believed|believing)" + _W + r"in" + _W + r"god\b",
    r"\bin" + _W + r"god" + _W + r"we" + _W + r"trust\b",
    r"\bgod" + _W + r"(?:is|was|will|has|had|loves|loved|made|created|gave|gives|says|said"
    r"|willing|forbid|knows)\b",                                   # God is good, God willing
    r"\bgod'?s" + _W + r"(?:love|grace|word|will|plan|mercy|name|house|children|people"
    r"|gift|blessing|creation|kingdom)\b",
    r"\b(?:word|son|house|love|grace|man|woman|people|kingdom|children|lamb|glory|will"
    r"|presence|name)" + _W + r"of" + _W + r"god\b",               # Son of God
    r"\b(?:a|the|our|your|their|his|her|one|no|false|true|almighty)" + _W + r"god\b",
    r"\bgod" + _W + r"of\b",                                       # the God of Abraham
    r"\bthank" + _W + r"god\b",                                    # Thank God
    r"\bgod" + _W + r"help" + _W + r"(?:us|me|you|him|her|them)\b",  # God help us
    # Jesus and Christ
    r"\bjesus" + _W + r"(?:said|says|loves|loved|died|is|was|wept|saves|came|will)\b",
    r"\bjesus" + _W + r"christ" + _W + r"(?:is|was|our|died|loves|has|will|the)\b",
    r"\bin" + _W + r"jesus'?" + _W + r"name\b",
    r"\b(?:trust|faith|believe|believes|believed|believing)" + _W + r"in" + _W
    + r"(?:jesus|christ)\b",
    r"\b(?:lord|praise|follow|follows|know|knows|pray" + _W + r"to)" + _W + r"jesus"
    r"(?:" + _W + r"christ)?\b",
    r"\bchrist" + _W + r"(?:is|was|our|the" + _W + r"lord|died|jesus|child|has|will)\b",
    r"\b(?:the|in|of|body" + _W + r"of)" + _W + r"christ\b",
    r"\bchrist'?s\b",
]
_KEEP_RE = re.compile("|".join("(?:%s)" % p for p in KEEP_PHRASES), re.IGNORECASE)
_HOLY_RE = re.compile("|".join("(?:%s)" % RULES[n] for n in HOLY_RULES), re.IGNORECASE)


class ProfanityFilter:
    """Finds swear words in a line of text. Works like a regular expression (finditer,
    search, sub) but skips God/Jesus/Christ when the line uses them respectfully."""

    def __init__(self, pattern, check_holy):
        self.pattern = pattern
        self.check_holy = check_holy

    def _kept(self, m, keep_spans):
        if not self.check_holy or not _HOLY_RE.fullmatch(m.group(0)):
            return False
        return any(a <= m.start() and m.end() <= b for a, b in keep_spans)

    def finditer(self, text):
        keep_spans = [k.span() for k in _KEEP_RE.finditer(text)] if self.check_holy else []
        return [m for m in self.pattern.finditer(text) if not self._kept(m, keep_spans)]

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
# Downloading subtitles from the internet (first choice)
# Uses the official OpenSubtitles.com service. It needs a free API key, which the
# person pastes in once (it's kept in Clean Cut's folder, never in this code).
# Subtitles that match the exact movie file are tried first. Every download is
# checked against the movie's sound so subtitles from a different release (shifted,
# or at a different frame rate) are lined up, or thrown out if they don't fit.
# --------------------------------------------------------------------------
OS_API = "https://api.opensubtitles.com/api/v1"
OS_AGENT = "CleanCut v1.5"
SETTINGS_PATH = os.path.join(CLEANCUT_HOME, "settings.json")
OS_KEY_MISSING = ("No OpenSubtitles key yet, so subtitles can't be downloaded. Get a free key at "
                  "opensubtitles.com/consumers and paste it into Clean Cut.")


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_setting(name, value):
    data = load_settings()
    if value:
        data[name] = value
    else:
        data.pop(name, None)
    os.makedirs(CLEANCUT_HOME, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SETTINGS_PATH)


def opensubtitles_key():
    return (os.environ.get("OPENSUBTITLES_API_KEY") or load_settings().get("opensubtitles_key") or "").strip()


def movie_hash(path):
    """The OpenSubtitles file fingerprint: file size plus the first and last 64 KB."""
    import struct
    size = os.path.getsize(path)
    if size < 131072:
        raise ValueError("file too small")
    h = size
    with open(path, "rb") as f:
        for where in (0, size - 65536):
            f.seek(where)
            for (n,) in struct.iter_unpack("<Q", f.read(65536)):
                h = (h + n) & 0xFFFFFFFFFFFFFFFF
    return "%016x" % h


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


def _os_request(path, key, params=None, body=None):
    import urllib.parse
    url = OS_API + path + ("?" + urllib.parse.urlencode(sorted(params.items())) if params else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Api-Key": key, "User-Agent": OS_AGENT, "Accept": "application/json",
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RuntimeError("OpenSubtitles didn't accept the key. Check it was pasted correctly.")
        if exc.code == 406 or exc.code == 429:
            raise RuntimeError("OpenSubtitles' daily download limit was reached. Try again tomorrow.")
        raise RuntimeError("OpenSubtitles had a problem (error %d)." % exc.code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RuntimeError("Couldn't reach OpenSubtitles. Check your internet connection. (%s)" % exc)


def check_key(key):
    """Raise RuntimeError if OpenSubtitles turns this key down. (Asks for a file that
    doesn't exist, which uses up no downloads.)"""
    try:
        _os_request("/download", key, body={"file_id": 0})
    except RuntimeError as exc:
        if "key" in str(exc):
            raise


def search_online(video, key):
    """English subtitle files for this movie, best first: exact file matches, then by title."""
    found, seen = [], set()

    def add(results):
        for item in results.get("data") or []:
            a = item.get("attributes") or {}
            if (a.get("language") or "").lower() not in ("en", "eng"):
                continue
            for fobj in a.get("files") or []:
                fid = fobj.get("file_id")
                if fid and fid not in seen:
                    seen.add(fid)
                    found.append({"file_id": fid, "exact": bool(a.get("moviehash_match")),
                                  "release": a.get("release") or fobj.get("file_name") or "",
                                  "downloads": a.get("download_count") or 0,
                                  "hearing_impaired": bool(a.get("hearing_impaired"))})
    try:
        add(_os_request("/subtitles", key, {"moviehash": movie_hash(video), "languages": "en"}))
    except ValueError:
        pass
    title, year = guess_title(video)
    if title:
        params = {"query": title.lower(), "languages": "en"}
        if year:
            params["year"] = year
        add(_os_request("/subtitles", key, params))
    found.sort(key=lambda s: (not s["exact"], -s["downloads"]))
    return found


def download_online(file_id, key, dest):
    info = _os_request("/download", key, body={"file_id": file_id, "sub_format": "srt"})
    link = info.get("link")
    if not link:
        raise RuntimeError(info.get("message") or "OpenSubtitles gave no download link.")
    with urllib.request.urlopen(urllib.request.Request(link, headers={"User-Agent": OS_AGENT}),
                                timeout=60) as r:
        raw = r.read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    with open(dest, "w", encoding="utf-8") as f:
        f.write(text)
    return dest


# ---- lining subtitles up with the movie's sound --------------------------
SYNC_STEP = 0.1                     # seconds per frame
SYNC_RANGE = 90.0                   # look this far either way for the right offset
SYNC_RATES = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)


def speech_frames(video, audio_index):
    """Bitmask (one bit per 0.1 s) of the moments the voice band is louder than usual."""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", video, "-map", "0:a:%d" % audio_index, "-vn", "-ac", "1",
         "-ar", "16000", "-af", "highpass=f=250,lowpass=f=3500,asetnsamples=n=1600,"
         "astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
         "-f", "null", "-"], capture_output=True, text=True, errors="replace", check=True)
    levels = []
    for line in proc.stdout.splitlines():
        if line.startswith("lavfi.astats.Overall.RMS_level="):
            v = line.split("=", 1)[1]
            levels.append(-120.0 if v in ("-inf", "inf", "nan") else float(v))
    if not levels:
        raise RuntimeError("Couldn't read the movie's sound.")
    cut = sorted(levels)[int(len(levels) * 0.5)]
    mask = 0
    for i, v in enumerate(levels):
        if v > cut:
            mask |= 1 << i
    return mask, len(levels)


def _cue_mask(cues, rate, frames):
    mask = 0
    for a, b, text in cues:
        if not _spoken(text).strip():
            continue
        i, j = int(a * rate / SYNC_STEP), int(b * rate / SYNC_STEP)
        if j > i:
            mask |= ((1 << (j - i)) - 1) << max(i, 0)
    return mask & ((1 << frames) - 1) if frames else mask


def _popcount(n):
    return n.bit_count() if hasattr(n, "bit_count") else bin(n).count("1")


def _best_shift(speech, cue_mask, frames, limit):
    """Try every shift; return (best shift in frames, how far above normal it stands)."""
    full = (1 << frames) - 1
    scores = []
    for s in range(-limit, limit + 1):
        shifted = (cue_mask << s if s >= 0 else cue_mask >> -s) & full
        scores.append((_popcount(shifted & speech), s))
    vals = [v for v, _ in scores]
    mean = sum(vals) / len(vals)
    sd = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5 or 1.0
    best, shift = max(scores)
    return shift, (best - mean) / sd


def sync_cues(cues, speech, frames):
    """Find the rate and offset that line the subtitles up with the speech.
    Returns (rate, offset_seconds, confidence) or None if nothing fits well."""
    limit = int(SYNC_RANGE / SYNC_STEP)
    results = []
    for rate in SYNC_RATES:
        shift, z = _best_shift(speech, _cue_mask(cues, rate, frames), frames, limit)
        results.append((z, rate, shift))
    z, rate, shift = max(results)
    if z < 6.0:
        return None
    # The two halves of the movie must agree, or this is a different cut of the film.
    half = frames // 2
    lo = (1 << half) - 1
    first = [c for c in cues if c[1] * rate < half * SYNC_STEP]
    second = [c for c in cues if c[0] * rate >= half * SYNC_STEP]
    if len(first) > 20 and len(second) > 20:
        m = _cue_mask(cues, rate, frames)
        s1, _ = _best_shift(speech & lo, m & lo, frames, limit)
        s2, _ = _best_shift(speech & ~lo, m & ~lo & ((1 << frames) - 1), frames, limit)
        if abs(s1 - s2) * SYNC_STEP > 1.0:
            return None
    return rate, shift * SYNC_STEP, z


def online_srt_path(video):
    return generated_srt_path(video).replace(os.sep + "generated_subs" + os.sep,
                                             os.sep + "online_subs" + os.sep)


def fetch_online_srt(video, audio_index, dest, progress=None, key=None):
    """Download English subtitles for this movie, check they fit its sound, and save them
    (lined up) to dest. Raises RuntimeError with a plain reason if none fit."""
    key = key or opensubtitles_key()
    if not key:
        raise RuntimeError(OS_KEY_MISSING)
    if progress:
        progress("search", "Looking for subtitles online")
    found = search_online(video, key)
    if not found:
        raise RuntimeError("OpenSubtitles has no English subtitles for this movie.")
    if progress:
        progress("listen", "Listening to the movie to check the subtitles' timing")
    speech, frames = speech_frames(video, audio_index)
    reasons = []
    with tempfile.TemporaryDirectory() as tmp:
        for n, cand in enumerate(found[:3]):
            if progress:
                progress("check", "Checking downloaded subtitles %d of %d" % (n + 1, min(3, len(found))))
            path = os.path.join(tmp, "%d.srt" % n)
            try:
                download_online(cand["file_id"], key, path)
                cues = parse_srt(path)
            except RuntimeError as exc:
                if "limit" in str(exc) or "key" in str(exc):
                    raise
                reasons.append(str(exc))
                continue
            if len(cues) < 20:
                reasons.append("a download had too few lines")
                continue
            fit = sync_cues(cues, speech, frames)
            if fit is None:
                if cand["exact"]:
                    fit = (1.0, 0.0, 0.0)   # made for this exact file: trust its timing
                else:
                    reasons.append("a download didn't match this movie's timing")
                    continue
            rate, offset, _ = fit
            fixed = [(a * rate + offset, b * rate + offset, t) for a, b, t in cues]
            fixed = [(max(0.0, a), b, t) for a, b, t in fixed if b > 0]
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            write_srt(fixed, dest)
            return {"release": cand["release"], "exact": cand["exact"],
                    "offset": round(offset, 1), "rate": rate}
    raise RuntimeError("None of the subtitles online fit this movie (%s)." % "; ".join(reasons[:3]))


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


def build_pattern(words=None, add=(), skip=()):
    """words: custom list that REPLACES the built-in filter (from --words).
    add: extra words on top. skip: built-in rule names to switch off."""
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
    return ProfanityFilter(compiled, check_holy)


def censor(text, pattern):
    """Replace each swear word with asterisks, keeping the rest of the line."""
    return pattern.sub("****", text)


# Things in a subtitle line that aren't spoken, so they shouldn't count toward timing.
_NON_SPEECH_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|[\u266a\u266b]+|^[A-Z][A-Z0-9 .'\-]{1,24}:\s*")


def _spoken(text):
    return re.sub(r"\s+", " ", _NON_SPEECH_RE.sub(" ", text)).strip()


def cue_hits(start, end, text, pattern, lead_pad=LEAD_PAD, tail_pad=TAIL_PAD,
             whole_line=WHOLE_LINE):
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
        return [(max(0.0, start - LINE_PAD), end + LINE_PAD, words)]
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


def find_hits(cues, pattern, lead_pad=LEAD_PAD, tail_pad=TAIL_PAD, whole_line=WHOLE_LINE):
    hits = []
    for start, end, text in cues:
        hits += cue_hits(start, end, text, pattern, lead_pad, tail_pad, whole_line)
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
    ap.add_argument("-o", "--output", help="output file (default: <name>.clean.mp4)")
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
    ap.add_argument("--online-subs", action="store_true",
                    help="only use subtitles downloaded from OpenSubtitles")
    ap.add_argument("--no-online", action="store_true",
                    help="don't look for subtitles on the internet")
    ap.add_argument("--opensubtitles-key", metavar="KEY",
                    help="save your free OpenSubtitles API key (opensubtitles.com/consumers)")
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

    if args.opensubtitles_key is not None:
        save_setting("opensubtitles_key", args.opensubtitles_key.strip())
        say("OpenSubtitles key saved." if args.opensubtitles_key.strip() else "OpenSubtitles key removed.")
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
    pattern = build_pattern(words_override, add, skip)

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
        elif step in ("search", "listen", "check"):
            say(pct)
    show.last = -1

    def make_from_audio():
        path = generated_srt_path(args.input)
        if not os.path.isfile(path):
            say("STAGE: Making subtitles from the audio")
            generate_srt(args.input, audio_index, path, show)
        return path

    def from_internet():
        path = online_srt_path(args.input)
        if not os.path.isfile(path):
            say("STAGE: Getting subtitles from the internet")
            info = fetch_online_srt(args.input, audio_index, path, show)
            say("Downloaded subtitles: %s%s" % (info["release"] or "OpenSubtitles",
                "" if not info["offset"] and info["rate"] == 1.0 else
                " (timing moved %+.1f s to fit this movie)" % info["offset"]))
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
        # 1st: the internet. 2nd: English text subtitles inside the movie. 3rd: make them.
        tried = []
        if not args.no_online:
            try:
                args.srt = from_internet()
            except (RuntimeError, subprocess.CalledProcessError) as exc:
                say("Internet subtitles: %s" % exc)
                tried.append("Internet: %s" % exc)
        if not args.srt and args.online_subs:
            sys.exit(tried[-1] if tried else "No subtitles found online.")
        if not args.srt and english is not None:
            sub_index = english
        elif not args.srt:
            tried.append("Built in: " + ("this movie has no subtitles built in." if not subs else
                         "no English text subtitles (picture subtitles can't be read as text)."))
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
                         whole_line=not args.word_only)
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

        output = args.output or os.path.splitext(args.input)[0] + ".clean.mp4"
        is_mp4 = output.lower().endswith((".mp4", ".m4v", ".mov"))
        cmd = ["ffmpeg", "-y", "-i", args.input, "-i", full_srt, "-i", context_srt,
               "-filter_complex_script", graph_file, "-map", "0:v?", "-map", "[a0]",
               "-map", "1:0", "-map", "2:0"]
        if args.keep_subs:
            cmd += ["-map", "0:s?"]
        if not is_mp4:
            cmd += ["-map", "0:t?"]
        sub_codec = "mov_text" if is_mp4 else "srt"
        cmd += ["-c:s", sub_codec,
                "-metadata:s:s:0", "title=" + full_title,
                "-metadata:s:s:0", "handler_name=" + full_title,
                "-metadata:s:s:0", "language=" + lang_tag, "-disposition:s:0", "default",
                "-metadata:s:s:1", "title=Mute Context",
                "-metadata:s:s:1", "handler_name=Mute Context",
                "-metadata:s:s:1", "language=" + lang_tag, "-disposition:s:1", "0"]
        vcodec = (["-c:v", "libx264", "-crf", "18", "-preset", "medium",
                   "-pix_fmt", "yuv420p"] if args.reencode else ["-c:v", "copy"])
        cmd += vcodec + ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", "192k",
                         "-ar", "48000", "-ac", "2", "-map_metadata", "0", "-map_chapters", "0"]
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
