#!/usr/bin/env python3
"""
Clean Cut - mute swear words in a movie using its subtitles.

Where the subtitles come from, in order:
  1. English text subtitles built into the movie.
  2. A subtitle file that goes with the movie (Movie.srt, Movie.en.srt, Subs/English.srt ...),
     checked against the movie's sound and lined up so the timing fits.
  3. Subtitles made from the audio on this Mac with whisper.cpp.
The cleaned copy is saved next to the original as "<Movie Name> (cleaned).mkv".
It finds the swear words and silences every subtitle line that contains one. Which words
are muted is set on the app's Settings page (saved in settings.json in Clean Cut's folder;
see DEFAULT_SETTINGS). Lines with God, Jesus, Christ or Lord are listed after the scan to
keep or mute (--keep-religious).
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
import threading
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
    # sexual words
    "sexual": r"\b(?:sex(?:y|ier|iest|ual|ually|uality|es|ed|ting)?|horny|horniest"
              r"|porn(?:o|s|ography|ographic)?|orgasms?|orgasmic|boob(?:s|ies)|tits|titty|titties"
              r"|penis(?:es)?|vaginas?|vaginal|blow ?jobs?|hand ?jobs?|erections?"
              r"|masturbat\w*)\b",
    # mild stand-ins: frick, frigging, freaking, effing
    "mild": r"\b(?:fri+ck(?:s|ed|ing|in|in'|en)?|fri+g(?:s|ged|ging|gin|gin')?"
            r"|frea+k(?:ing|in|in')|eff(?:ing|in|in')?)\b",
    # Jeez and Geez (on their own switch; kept by default)
    "jeez": r"\b(?:j+e+e+z+|g+e+e+z+|jeezy|jeepers)\b",
    # God, Jesus, Christ and Lord: muted unless a line is kept after the scan (see religious_lines)
    "god": r"\bgod\b",
    "jesus": r"\b(?:jesus|jeezus)\b",
    "christ": r"\b(?:christ|chris+akes?|christsakes?)\b",
    "lord": r"\b(?:lord|lordy)\b",
    # already-censored spellings in subtitles: f**k, sh*t, b*tch, a**hole
    "obscured": r"(?<!\w)(?:f[*#@$%]+(?:k\w*|ing)|sh[*#@$%]+t\w*|b[*#@$%]+tch\w*"
                r"|a[*#@$%]{2}(?:hole)?)(?!\w)",
}

# God, Jesus, Christ and Lord. They're muted unless you choose to keep a line after the scan
# (the app lists every line they're in so you can decide).
HOLY_RULES = ("god", "jesus", "christ", "lord")
_HOLY_RE = re.compile("|".join("(?:%s)" % RULES[n] for n in HOLY_RULES), re.IGNORECASE)
_DICK_NAME_RE = re.compile(r"Dick")   # capital D, rest lower case: a name (Dick Van Dyke, Moby Dick)


def is_holy(word):
    return bool(_HOLY_RE.fullmatch(word))


class ProfanityFilter:
    """Finds swear words in a line of text. Works like a regular expression (finditer,
    search, sub). keep_holy=True leaves God, Jesus, Christ and Lord alone in that line, and
    "Dick" with a capital D is left alone as a name when dick_name is on."""

    def __init__(self, pattern, dick_name=False):
        self.pattern = pattern
        self.dick_name = dick_name

    def _kept(self, m, text, keep_holy):
        word = m.group(0)
        if self.dick_name and _DICK_NAME_RE.fullmatch(word) and not text.isupper():
            return True
        return keep_holy and is_holy(word)

    def finditer(self, text, keep_holy=False):
        return [m for m in self.pattern.finditer(text) if not self._kept(m, text, keep_holy)]

    def search(self, text, keep_holy=False):
        found = self.finditer(text, keep_holy)
        return found[0] if found else None

    def sub(self, repl, text, keep_holy=False):
        out, last = [], 0
        for m in self.finditer(text, keep_holy):
            out.append(text[last:m.start()])
            out.append(repl)
            last = m.end()
        out.append(text[last:])
        return "".join(out)


def religious_lines(cues, pattern):
    """Every subtitle line with God, Jesus, Christ or Lord in it, for the person to keep or mute.
    Each: {"i": line number, "start": seconds, "parts": [[text, kind]...], "also": [other
    swear words in the line]}. kind is "holy", "swear" or "" for plain text."""
    out = []
    for i, (start, end, text) in enumerate(cues):
        found = pattern.finditer(text)
        if not any(is_holy(m.group(0)) for m in found):
            continue
        parts, last = [], 0
        for m in found:
            if m.start() > last:
                parts.append([text[last:m.start()], ""])
            parts.append([m.group(0), "holy" if is_holy(m.group(0)) else "swear"])
            last = m.end()
        if last < len(text):
            parts.append([text[last:], ""])
        out.append({"i": i, "start": round(start, 2), "parts": parts,
                    "also": [m.group(0) for m in found if not is_holy(m.group(0))]})
    return out


def kept_lines(cues, keep):
    """keep: [[line number, line text], ...] chosen in the app. Returns the line numbers whose
    text still matches (so a list made for other subtitles can't keep the wrong lines)."""
    good = set()
    for item in keep or []:
        try:
            i, text = int(item[0]), str(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= i < len(cues) and cues[i][2] == text:
            good.add(i)
    return good


TIME_RE = re.compile(
    r"(?:(\d+):)?(\d+):(\d+)[,.](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[,.](\d+)"
)


def say(msg):
    print(msg, flush=True)


_WATCH = threading.local()


def watch_processes(callback):
    """callback(process) is told about every program this thread starts (and callback(None)
    when it ends), so the app can stop it the moment Cancel is pressed."""
    _WATCH.callback = callback


def run(cmd, **kw):
    callback = getattr(_WATCH, "callback", None)
    if callback is None:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, errors="replace", **kw)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, errors="replace",
                            start_new_session=True, **kw)
    callback(proc)
    try:
        out, err = proc.communicate()
    finally:
        callback(None)
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, 0, out, err)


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
# Subtitle files next to the movie (second choice)
# See find_sidecar_subs for the names it looks for (.srt, .vtt, .ass and .ssa work). The file is checked against the movie's sound and lined
# up if it's early, late, or made for a copy at a different frame rate.
# --------------------------------------------------------------------------
SIDECAR_EXTS = (".srt", ".vtt", ".ass", ".ssa")
SIDECAR_TAGS = ("", ".en", ".eng", ".english")


def folder_srt_path(video):
    """Where the lined-up copy of a subtitle file from the movie's folder is kept."""
    return generated_srt_path(video).replace(os.sep + "generated_subs" + os.sep,
                                             os.sep + "folder_subs" + os.sep)


def find_sidecar_subs(video):
    """English subtitle files that belong to this movie, best first:
    1. named like the movie: Movie.srt, Movie.en.srt, Movie.English.srt, Movie.eng.sdh.srt ...
    2. starting with the movie's name: Movie.1080p.YIFY.srt ...
    3. in a Subs or Subtitles folder next to it: Subs/English.srt, Subs/Movie/2_English.srt ...
    4. the only subtitle file in a folder that holds only this one movie.
    Forced (foreign-parts-only) and non-English files are skipped."""
    folder = os.path.dirname(os.path.abspath(video))
    stem = os.path.splitext(os.path.basename(video))[0].lower()
    lang_ok = {"", "en", "eng", "english", "sdh", "hi", "cc", "full", "default"}
    other_lang = re.compile(r"(?:^|[ ._\-\[\(])(?:fr|fre|fra|french|es|spa|spanish|de|ger|deu|german|it|ita|"
                            r"italian|pt|por|portuguese|nl|dut|dutch|ru|rus|russian|ar|ara|arabic|zh|chi|"
                            r"chinese|ja|jpn|japanese|ko|kor|korean|forced)(?:$|[ ._\-\]\)])", re.I)
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    subs = [n for n in names if n.lower().endswith(SIDECAR_EXTS) and not n.startswith(".")]
    ranked = []
    for n in subs:
        low = os.path.splitext(n)[0].lower()
        if low == stem:
            ranked.append((0, n))
        elif low.startswith(stem + "."):
            tags = set(low[len(stem) + 1:].split("."))
            if tags <= lang_ok:
                ranked.append((1, n))
            elif not other_lang.search(low[len(stem):]):
                ranked.append((2, n))
        elif low.startswith(stem) and not other_lang.search(low[len(stem):]):
            ranked.append((2, n))
    found = [os.path.join(folder, n) for _, n in sorted(ranked)]
    # Subs / Subtitles folders (how many downloaded movies come)
    for sub_dir in names:
        path = os.path.join(folder, sub_dir)
        if sub_dir.lower() not in ("subs", "sub", "subtitles", "subtitle") or not os.path.isdir(path):
            continue
        cands = []
        for root, _, files in os.walk(path):
            for n in files:
                low = n.lower()
                if low.endswith(SIDECAR_EXTS) and re.search(r"(?:^|[^a-z])(?:en|eng|english)(?:[^a-z]|$)", low) \
                        and "forced" not in low:
                    cands.append(os.path.join(root, n))
        # the biggest English file is usually the full one (SDH, or the most complete)
        found += sorted(cands, key=lambda p: -os.path.getsize(p))
    if not found and len(subs) == 1:
        videos = [n for n in names if n.lower().endswith((".mp4", ".mkv", ".m4v", ".mov", ".avi"))
                  and ".clean" not in n.lower() and "(cleaned)" not in n.lower()]
        if len(videos) == 1 and not other_lang.search(subs[0]):
            found.append(os.path.join(folder, subs[0]))
    return found


def _read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


# ---- lining subtitles up with the movie's sound --------------------------
SYNC_STEP = 0.1                     # seconds per frame
SYNC_RANGE = 90.0                   # look this far either way for the right offset
SYNC_RATES = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)


def speech_frames(video, audio_index):
    """Bitmask (one bit per 0.1 s) of the moments the voice band is louder than usual."""
    proc = run(
        ["ffmpeg", "-v", "error", "-i", video, "-map", "0:a:%d" % audio_index, "-vn", "-ac", "1",
         "-af", "aresample=16000,highpass=f=250,lowpass=f=3500,asetnsamples=n=1600:p=0,"
         "astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
         "-f", "null", "-"])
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
    """Try every shift. Returns (best shift in frames, how far above normal it stands,
    share of subtitle time that lands on speech at the best shift, the same share at the
    best shift at least 3 seconds away from it)."""
    full = (1 << frames) - 1
    total = _popcount(cue_mask) or 1
    scores = []
    for s in range(-limit, limit + 1):
        shifted = (cue_mask << s if s >= 0 else cue_mask >> -s) & full
        scores.append((_popcount(shifted & speech), s))
    vals = [v for v, _ in scores]
    mean = sum(vals) / len(vals)
    sd = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5 or 1.0
    best, shift = max(scores)
    far = max([v for v, s in scores if abs(s - shift) * SYNC_STEP >= 3.0] or [0])
    return shift, (best - mean) / sd, best / float(total), far / float(total)


def _fits(z, share, far_share):
    """Sure enough that the subtitles line up at this shift?"""
    return z >= 6.0 or (z >= 4.0 and share >= 0.7 and share - far_share >= 0.15)


def sync_cues(cues, speech, frames):
    """Find the rate and offset that line the subtitles up with the speech.
    Returns (rate, offset_seconds, confidence) or None if nothing fits well."""
    limit = min(int(SYNC_RANGE / SYNC_STEP), max(10, frames // 2))
    results = []
    for rate in SYNC_RATES:
        shift, z, share, far = _best_shift(speech, _cue_mask(cues, rate, frames), frames, limit)
        results.append((z, share, far, rate, shift))
    best = max(results)
    plain = [r for r in results if r[3] == 1.0][0]
    if plain[0] >= best[0] * 0.97 and _fits(*plain[:3]):
        best = plain   # no speed change is far more common; prefer it when it fits as well
    z, share, far, rate, shift = best
    if not _fits(z, share, far):
        return None
    # The two halves of the movie must agree, or this is a different cut of the film.
    half = frames // 2
    lo = (1 << half) - 1
    full = (1 << frames) - 1
    first = [c for c in cues if c[1] * rate < half * SYNC_STEP]
    second = [c for c in cues if c[0] * rate >= half * SYNC_STEP]
    if len(first) > 20 and len(second) > 20:
        m = _cue_mask(cues, rate, frames)
        s1 = _best_shift(speech & lo, m & lo, frames, limit)[0]
        s2 = _best_shift(speech & ~lo & full, m & ~lo & full, frames, limit)[0]
        if abs(s1 - s2) * SYNC_STEP > 1.0:
            return None
    return rate, shift * SYNC_STEP, z


def prepare_sidecar(src, video, audio_index, dest, progress=None):
    """Copy a subtitle file from the movie's folder to dest as clean UTF-8 SRT, lined up with
    the movie's sound when the check is sure. Returns (lines, seconds moved or None if the
    timing couldn't be confirmed)."""
    with tempfile.TemporaryDirectory() as tmp:
        srt = os.path.join(tmp, "in.srt")
        text = _read_text(src)
        if src.lower().endswith(".srt"):
            with open(srt, "w", encoding="utf-8") as f:
                f.write(text)
        else:
            utf8 = os.path.join(tmp, "in" + os.path.splitext(src)[1].lower())
            with open(utf8, "w", encoding="utf-8") as f:
                f.write(text)
            run(["ffmpeg", "-y", "-v", "error", "-i", utf8, "-c:s", "srt", srt])
        cues = parse_srt(srt)
    if not cues:
        raise RuntimeError("%s has no readable subtitle lines." % os.path.basename(src))
    moved = None
    if len(cues) >= 20:
        if progress:
            progress("listen", "Checking the subtitle file's timing against the movie")
        speech, frames = speech_frames(video, audio_index)
        fit = sync_cues(cues, speech, frames)
        if fit:
            rate, offset, _ = fit
            moved = 0.0 if rate == 1.0 and abs(offset) < 0.15 else offset
            if moved:
                cues = [(a * rate + offset, b * rate + offset, t) for a, b, t in cues]
                cues = [(max(0.0, a), b, t) for a, b, t in cues if b > 0]
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    write_srt(cues, dest)
    return len(cues), moved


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
    import urllib.parse
    title, year = guess_title(video)
    if not title:
        return os.path.splitext(os.path.basename(video))[0]
    fallback = title if not title.islower() else title.title()

    def norm(t):
        t = t.lower().replace("&", "and").replace("'", "").replace("\u2019", "")
        return re.sub(r"[^a-z0-9]+", " ", t).strip()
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
        # Same letters, ignoring capitals, spaces, punctuation and a leading "The"
        # ("spiderman into the spider verse" = "Spider-Man: Into the Spider-Verse").
        if re.sub(r"^the|\s", "", a) == re.sub(r"^the|\s", "", b):
            return name
    return fallback


def cleaned_output_path(video, title=None, ext="mkv"):
    title = title or official_title(video)
    safe = re.sub(r"\s*:\s*", " - ", title)
    safe = re.sub(r'[/\\?%*|"<>\x00-\x1f]', "", safe).strip(" .") or "Movie"
    return os.path.join(os.path.dirname(os.path.abspath(video)), safe + " (cleaned)." + ext)


def parse_srt(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        blocks = re.split(r"\n\s*\n", f.read().replace("\r\n", "\n").replace("\r", "\n"))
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
# What each word rule covers, for the Settings page. God, Jesus, Christ and Lord are set
# line by line after each scan (religious_lines).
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
    ("jeez", "jeez", "geez, jeepers"),
    ("piss", "piss", "pissed, pissing ..."),
    ("obscured", "already-starred spellings", "f**k, sh*t, b*tch in the subtitles"),
    ("sexual", "sexual words", "sex, sexy, horny, porn, boobs, tits, penis, blowjob ..."),
    ("mild", "mild words", "frick, fricking, frigging, freaking, effing"),
]
ALLOWED_BY_DEFAULT = ("crap", "jeez")
DEFAULT_SETTINGS = {
    "words": {rule: "allow" if rule in ALLOWED_BY_DEFAULT else "mute"
              for rule, _, _ in WORD_LABELS},   # rule -> "mute" or "allow"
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
    for key, choices in (("words", ("mute", "allow")),):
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
    return ProfanityFilter(compiled, settings["dick_name"] and "dick" not in skip)


def censor(text, pattern, keep_holy=False):
    """Replace each swear word with asterisks, keeping the rest of the line."""
    return pattern.sub("****", text, keep_holy)


# Things in a subtitle line that aren't spoken, so they shouldn't count toward timing.
_NON_SPEECH_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|[\u266a\u266b]+|^[A-Z][A-Z0-9 .'\-]{1,24}:\s*")


def _spoken(text):
    return re.sub(r"\s+", " ", _NON_SPEECH_RE.sub(" ", text)).strip()


def cue_hits(start, end, text, pattern, lead_pad=LEAD_PAD, tail_pad=TAIL_PAD,
             whole_line=WHOLE_LINE, line_pad=LINE_PAD, keep_holy=False):
    """Return (mute_start, mute_end, word) for the swear words in one subtitle line.

    whole_line (the default): silence the entire time the line is on screen, plus LINE_PAD
    on each side, and return one entry for the line. Otherwise the moment each word is
    spoken is estimated from where it sits in the line, then padded on both sides.
    """
    spoken = _spoken(text)
    matches = list(pattern.finditer(spoken, keep_holy))
    if not matches:   # e.g. the swear word was inside (parentheses): fall back to the raw text
        spoken = re.sub(r"\s+", " ", text).strip()
        matches = list(pattern.finditer(spoken, keep_holy))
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
              line_pad=LINE_PAD, keep=()):
    """keep: line numbers where God, Jesus, Christ and Lord are kept (see kept_lines)."""
    hits = []
    for i, (start, end, text) in enumerate(cues):
        hits += cue_hits(start, end, text, pattern, lead_pad, tail_pad, whole_line, line_pad,
                         i in keep)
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
    ap.add_argument("--sub-file", metavar="FILE",
                    help="use this subtitle file (.srt, .vtt, .ass), lined up with the movie's sound")
    ap.add_argument("--keep-religious", metavar="FILE",
                    help="JSON list of [line number, line text] where God/Jesus/Christ are kept")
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
        elif step == "listen":
            say(pct)
    show.last = -1

    def from_folder(src):
        path = folder_srt_path(args.input)
        say("STAGE: Reading %s" % os.path.basename(src))
        n, moved = prepare_sidecar(src, args.input, audio_index, path, show)
        say("Using the subtitle file %s (%d lines; %s)." % (
            os.path.basename(src), n, "timing confirmed" if moved == 0 else
            "timing moved %+.1f s to fit this movie" % moved if moved else
            "timing couldn't be checked, used as is"))
        return path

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
    elif args.sub_file:
        try:
            args.srt = from_folder(args.sub_file)
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            sys.exit("Couldn't use %s: %s" % (args.sub_file, exc))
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
        # 1st: English text subtitles inside the movie. 2nd: a subtitle file next to the
        # movie. 3rd: make them from the audio.
        tried = []
        if english is not None:
            sub_index = english
        else:
            tried.append("Built in: " + ("this movie has no subtitles built in." if not subs else
                         "no English text subtitles (picture subtitles can't be read as text)."))
            for src in find_sidecar_subs(args.input):
                try:
                    args.srt = from_folder(src)
                    break
                except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
                    tried.append("%s: %s" % (os.path.basename(src), exc))
            else:
                tried.append("Subtitle file: none next to the movie (name it like the movie, e.g. %s.srt)."
                             % os.path.splitext(os.path.basename(args.input))[0])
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
        keep = set()
        if args.keep_religious:
            with open(args.keep_religious, encoding="utf-8") as f:
                keep = kept_lines(full_cues, json.load(f))
            say("Keeping God/Jesus/Christ in %d line(s), as chosen." % len(keep))
        hits = find_hits(full_cues, pattern, args.lead_pad, args.tail_pad,
                         whole_line=settings["whole_line"] and not args.word_only,
                         line_pad=settings["line_pad"], keep=keep)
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
        write_srt([(a, b, censor(text, pattern, i in keep)) for i, (a, b, text) in enumerate(full_cues)],
                  full_srt)

        # Safety track: ONLY the lines that contain a swear word, with the word starred out
        # and the rest of the line intact.
        safety_cues = []
        seen = set()
        for i, (a, b, text) in enumerate(full_cues):
            if not pattern.search(text, i in keep):
                continue
            cue = (round(a, 2), round(b, 2), censor(text, pattern, i in keep))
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
