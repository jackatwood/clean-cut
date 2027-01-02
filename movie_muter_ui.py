#!/usr/bin/env python3
"""
Clean Cut - a simple, sleek window for mute_profanity_v3_fixed.py

Run it by dropping movies onto Clean Cut.app (built by Build Clean Cut.command).
It starts a tiny server that only listens on your own Mac (127.0.0.1) and opens
a page in your browser. Nothing is uploaded anywhere.

Keep this file next to mute_profanity_v3_fixed.py (the app does that for you).
"""
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

IS_WIN = os.name == "nt"
FROZEN = bool(getattr(sys, "frozen", False))   # the Windows app (built with PyInstaller)
MACHINE = "PC" if IS_WIN else "Mac"
if IS_WIN:   # ffmpeg, ffprobe and whisper-cli ship in the app's bin folder
    _exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    os.environ["PATH"] = os.pathsep.join([os.path.join(_exe_dir, "bin"), _exe_dir, os.environ.get("PATH", "")])
else:
    os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")
os.environ["PYTHONUNBUFFERED"] = "1"

HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
CORE_PATH = os.path.join(HERE, "mute_profanity_v3_fixed.py")
APP_DIR = os.environ.get("MOVIE_MUTER_HOME") or (
    os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "CleanCut") if IS_WIN
    else os.path.expanduser("~/Library/Application Support/CleanCut"))
INSTALL_FFMPEG = ("Reinstall Clean Cut from https://jackatwood.github.io/clean-cut/" if IS_WIN
                  else "Open Terminal and run:  brew install ffmpeg")
INSTALL_WHISPER = ("Reinstall Clean Cut from https://jackatwood.github.io/clean-cut/" if IS_WIN
                   else "Open Terminal and run:  brew install whisper-cpp")
STATE_FILE = os.path.join(APP_DIR, "server.json")
LEAD_PAD = 0.60  # subtitle timing only says roughly when a word is spoken,
TAIL_PAD = 0.50  # so mute a little early and a little late
VERSION = "7.4"

DEFAULT_OPTS = {"preview": False}
ACTIVE = ("probing", "queued", "scanning", "encoding")   # working right now
BUSY = ACTIVE + ("choose", "review")   # working, or waiting for the person (track choice, God/Jesus lines)

TIME_RE = re.compile(r"time=\s*(-?)(\d+):(\d+):(\d+(?:\.\d+)?)")
SPEED_RE = re.compile(r"speed=\s*([0-9.]+)x")

TOKEN = ""
PORT = [0]
START = time.time()
CLIENT_SEEN = [time.time()]
BYE = [0.0]
LOCK = threading.RLock()
WAKE = threading.Event()
JOBS = []
LAST_OPTS = [dict(DEFAULT_OPTS)]


# --------------------------------------------------------------------------
# Core script access
# --------------------------------------------------------------------------
_core = [None]


def core():
    if _core[0] is None and FROZEN:
        import mute_profanity_v3_fixed as mod
        _core[0] = mod
    if _core[0] is None:
        spec = importlib.util.spec_from_file_location("mute_core", CORE_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _core[0] = mod
    return _core[0]


class Cancelled(Exception):
    """The person pressed Cancel."""


def checkpoint(job):
    if job.cancel_requested:
        raise Cancelled()


class UserError(Exception):
    def __init__(self, message, detail=""):
        Exception.__init__(self, message)
        self.message = message
        self.detail = detail


def human_gb(n):
    return "%.1f GB" % (n / (1024.0 ** 3))


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------
class Job(object):
    def __init__(self, path, opts):
        self.id = secrets.token_hex(4)
        self.path = path
        self.name = os.path.basename(path)
        self.opts = dict(opts)
        self.status = "probing"
        self.percent = 0.0
        self.eta = None
        self.cues = 0
        self.hits = []
        self.silenced = 0.0
        self.mutes = []      # [start, end] of each silenced stretch, for the timeline
        self.lines = []      # [start, censored subtitle line] for each muted line
        self.duration = 0.0
        self.generate = False   # True: make subtitles from the audio with whisper.cpp
        self.srt_path = None    # subtitles from a file in the folder or made from the audio
        self.settings = None    # the Settings page's choices, fixed when the movie starts
        self.sidecars = []      # subtitle files that go with the movie
        self.religious = []     # every caught line, for the person to keep or mute
        self.cuts = []          # [start, end] of each stretch to cut out of the movie
        self.keep = []          # [line number, text] of the lines they chose to keep
        self.cue_list = []
        self.export_next = False   # scanned and reviewed: export when the worker gets to it
        self.english_track = None   # best English text track inside the movie, if any
        self.fallback = ""
        self.gen_percent = None
        self.out_path = None
        self.error = ""
        self.detail = ""
        self.preview = False
        self.nothing = False
        self.proc = None
        self.cancel_requested = False
        self.audio_options = []
        self.sub_options = []
        self.audio_default = 0
        self.sub_default = 0
        self.audio_track = None
        self.sub_track = None
        self.track_desc = ""
        self.sub_note = ""
        self.sub_tracks = []
        self.stage = "Reading the movie's tracks"
        self.started_at = None

    def public(self):
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "status": self.status,
            "percent": round(self.percent, 1),
            "eta": self.eta,
            "cues": self.cues,
            "hit_count": len(self.hits),
            "hits": self.hits,
            "silenced": round(self.silenced, 1),
            "mutes": self.mutes,
            "lines": self.lines,
            "duration": round(self.duration, 1),
            "generate": self.generate,
            "gen_percent": None if self.gen_percent is None else round(self.gen_percent, 1),
            "out_name": os.path.basename(self.out_path) if self.out_path else "",
            "out_folder": "" if not self.out_path or os.path.dirname(self.out_path) == os.path.dirname(self.path)
                          else os.path.basename(os.path.dirname(self.out_path)) or os.path.dirname(self.out_path),
            "error": self.error,
            "detail": self.detail,
            "preview": self.preview,
            "nothing": self.nothing,
            "track": self.track_desc,
            "sub_note": self.sub_note,
            "religious": self.religious,
            "cuts": self.cuts,
            "kept": [k[0] for k in self.keep],
            "whole_line": bool(self.settings["whole_line"]) if self.settings else True,
            "fallback": self.fallback,
            "stage": self.stage,
            "audio_options": self.audio_options,
            "sub_options": self.sub_options,
            "audio_default": self.audio_default,
            "sub_default": self.sub_default,
        }


def add_jobs(paths, opts):
    added = []
    LAST_OPTS[0] = dict(opts)
    with LOCK:
        for p in paths:
            p = os.path.abspath(os.path.expanduser(p))
            if not os.path.isfile(p):
                continue
            if any(j.path == p and j.status in BUSY for j in JOBS):
                continue
            job = Job(p, opts)
            JOBS.append(job)
            added.append(job)
    for job in added:
        # Reading the track list is quick, so do it right away even if another movie is exporting.
        threading.Thread(target=inspect_job, args=(job,), daemon=True).start()
    return added


def find_job(job_id):
    with LOCK:
        for j in JOBS:
            if j.id == job_id:
                return j
    return None


def notify(title, text):
    if IS_WIN:
        return
    def esc(s):
        return s.replace("\\", "\\\\").replace('"', '\\"')
    try:
        subprocess.Popen(
            ["osascript", "-e",
             'display notification "%s" with title "%s"' % (esc(text), esc(title))],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def fail(job, message, detail=""):
    job.status = "failed"
    job.error = message
    job.detail = detail
    job.eta = None
    notify("Clean Cut", "Couldn't finish " + job.name)


def inspect_job(job):
    """Read the movie's audio and subtitle tracks so the person can pick which ones to use."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return fail(job, "ffmpeg isn't installed yet.",
                    INSTALL_FFMPEG)
    if not FROZEN and not os.path.isfile(CORE_PATH):
        return fail(job, "mute_profanity_v3_fixed.py is missing from the app.",
                    "Rebuild the app by double-clicking Build Clean Cut.command.")
    try:
        c = core()
        try:
            streams = c.probe(job.path)
        except Exception as exc:
            return fail(job, "I can't read that file as a video.",
                        "ffprobe couldn't open it. Is it a movie file?\n\n" + str(exc))
        audio, subs = c.list_tracks(streams)
        job.sub_tracks = subs
        if not audio:
            return fail(job, "This file has no audio track, so there's nothing to mute.")
        job.audio_options = [{"i": t["index"], "label": t["label"]} for t in audio]
        # Automatic (the default): 1st English subtitles inside the movie, 2nd a subtitle file
        # that goes with it, 3rd subtitles made from the audio. Each can also be picked alone.
        job.sub_options = [{"i": -2, "label": "Automatic (best available)", "usable": True}]
        job.sub_options += [{"i": t["index"], "label": "Built in: " + re.sub(r"^\d+\.\s*", "", t["label"]), "usable": t["usable"]}
                            for t in subs]
        job.sidecars = c.find_sidecar_subs(job.path)
        job.sub_options += [{"i": -10 - k, "label": "File: " + sidecar_label(job, f), "usable": True}
                            for k, f in enumerate(job.sidecars)]
        job.sub_options.append({"i": -3, "label": "Choose a subtitle file...", "usable": True})
        job.sub_options.append({"i": -1, "label": "Make subtitles from the audio", "usable": True})
        job.audio_default = c.suggest_audio(audio)
        job.sub_default = -2
        job.english_track = c.english_track(subs)
        if job.english_track is None and not job.sidecars:
            # No subtitles to choose between: making them from the audio is the only way,
            # so there's no "Automatic" choice.
            job.sub_options = [o for o in job.sub_options if o["i"] != -2]
            job.sub_default = -1
        if job.english_track is not None and subs[job.english_track]["picture"]:
            job.fallback = ("the English picture subtitles built into the movie. It reads the words in each picture "
                            "with your %s's built-in text recognition, which takes a minute or two" % MACHINE)
        elif job.english_track is not None:
            job.fallback = "the English subtitles built into the movie"
        elif job.sidecars:
            job.fallback = "the subtitle file " + sidecar_label(job, job.sidecars[0])
        else:
            job.fallback = "subtitles made from the audio"
        if job.english_track is None:
            if not subs:
                job.sub_note = "This movie has no subtitles built in."
            elif c.suggest_subtitle(subs) is None:
                job.sub_note = "This movie's built-in subtitles are a kind of picture Clean Cut can't read."
            else:
                job.sub_note = "This movie has no English subtitles built in."
    except Exception as exc:
        return fail(job, "Something unexpected happened.", "%s: %s" % (type(exc).__name__, exc))
    with LOCK:
        if job.cancel_requested or job.status == "cancelled":
            return
        job.status = "choose"
        job.stage = "Pick the tracks to use"


def sidecar_label(job, path):
    """File name, with the folder it's in when that isn't the movie's own folder."""
    rel = os.path.relpath(path, os.path.dirname(job.path))
    return rel if not rel.startswith("..") else os.path.basename(path)


def add_sub_file(job, path):
    """A subtitle file the person picked by hand. Returns the new menu option."""
    with LOCK:
        if path in job.sidecars:
            k = job.sidecars.index(path)
        else:
            job.sidecars.append(path)
            k = len(job.sidecars) - 1
            job.sub_options.insert(len(job.sub_options) - 2,
                                   {"i": -10 - k, "label": "File: " + sidecar_label(job, path), "usable": True})
    return {"i": -10 - k, "label": "File: " + sidecar_label(job, path)}


def start_job(job, audio, sub, cuts=""):
    """The person picked their tracks: queue the movie. Returns an error message or ''."""
    with LOCK:
        if job is None or job.status != "choose":
            return "That movie isn't waiting for a track choice."
        try:
            audio, sub = int(audio), int(sub)
        except (TypeError, ValueError):
            return "Pick an audio track and a subtitle track."
        a = [o for o in job.audio_options if o["i"] == audio]
        s = [o for o in job.sub_options if o["i"] == sub and o["usable"]]
        if not a:
            return "That audio track isn't available."
        if not s:
            return "Clean Cut can't read that kind of picture subtitle. Pick another one."
        if sub == -3:
            return "Choose a subtitle file first."
        if sub <= -10 and -10 - sub >= len(job.sidecars):
            return "That subtitle file isn't available."
        if sub == -1 and not core().find_whisper():
            return core().WHISPER_MISSING
        try:
            job.cuts = core().parse_cuts(cuts)
            if job.cuts:
                job.cuts = core().fit_cuts(job.cuts, core().media_duration(job.path))
        except ValueError as exc:
            return str(exc)
        job.generate = (sub == -1)

        def plain(label):
            return re.sub(r"^(Built in: )?\d*\.?\s*", "", label)
        job.audio_track, job.sub_track = audio, sub
        if job.generate:
            job.track_desc = "audio track %d (%s) and subtitles made from the audio" % (
                audio + 1, plain(a[0]["label"]))
        elif sub < 0:
            job.track_desc = "audio track %d (%s)" % (audio + 1, plain(a[0]["label"]))
        else:
            job.track_desc = "audio track %d (%s) and subtitle track %d (%s)" % (
                audio + 1, plain(a[0]["label"]), sub + 1, plain(s[0]["label"]))
        job.status = "queued"
        job.stage = "Waiting to start"
    WAKE.set()
    return ""


def make_subtitles(job, c):
    """Listen to the chosen audio track and write subtitles (kept, so it's done only once)."""
    job.srt_path = c.generated_srt_path(job.path)
    if os.path.isfile(job.srt_path):
        return
    job.gen_percent = 0.0
    job.stage = "Getting ready to make subtitles"

    def progress(step, pct):
        checkpoint(job)   # stops the speech model download too
        if step == "download":
            job.stage = "Downloading the speech models (one time only, about 1.1 GB): %d%%" % pct
            job.gen_percent = 0.0
        elif step == "audio":
            job.stage = "Reading the audio"
        else:
            job.stage = ("Listening to the movie and writing subtitles" if pct < c.MAIN_SHARE else
                         "Listening again to catch hard-to-hear words")
            job.gen_percent = pct

    def keep(proc):
        job.proc = proc
        if job.cancel_requested:
            stop_process(proc)
    try:
        c.generate_srt(job.path, job.audio_track, job.srt_path, progress, keep)
    except Exception as exc:
        checkpoint(job)
        msg = str(exc)
        if msg == c.WHISPER_MISSING:
            raise UserError("Making subtitles needs whisper.cpp.",
                            INSTALL_WHISPER)
        raise UserError("Couldn't make subtitles for this movie.", msg)
    finally:
        job.proc = None
        job.gen_percent = None


def use_sidecar(job, c, src):
    """Line up a subtitle file with the movie's sound. Returns '' or the reason it failed."""
    job.stage = "Reading " + os.path.basename(src)

    def progress(step, text):
        checkpoint(job)
        job.stage = text
    path = c.folder_srt_path(job.path)
    try:
        n, moved = c.prepare_sidecar(src, job.path, job.audio_track, path, progress)
    except Cancelled:
        raise
    except subprocess.CalledProcessError as exc:
        checkpoint(job)
        return "ffmpeg couldn't read it: " + ((exc.stderr or "").strip()[-200:] or str(exc))
    except Exception as exc:
        checkpoint(job)
        return str(exc)
    checkpoint(job)
    job.srt_path = path
    job.track_desc += " and the subtitle file " + sidecar_label(job, src)
    if moved:
        job.sub_note = "%s was re-timed %+.1f seconds to fit this movie." % (os.path.basename(src), moved)
    elif moved is None:
        job.sub_note = ("Clean Cut couldn't confirm that %s fits this movie, so it was used as is. "
                        "Check that the muted lines look right." % os.path.basename(src))
    else:
        job.sub_note = "%s fits this movie's timing." % os.path.basename(src)
    return ""


def choose_subtitles(job, c):
    """Automatic: 1st English subtitles in the movie, 2nd a subtitle file that goes with it,
    3rd made from the audio."""
    mode = job.sub_track
    if mode == -1:
        return make_subtitles(job, c)
    if mode >= 0:
        return
    if mode <= -10:
        why = use_sidecar(job, c, job.sidecars[-10 - mode])
        if why:
            raise UserError("Couldn't use that subtitle file.", why)
        return
    if job.english_track is not None:
        job.sub_track = job.english_track
        job.track_desc += " and the movie's own English subtitles"
        return
    reasons = []
    for src in job.sidecars:
        why = use_sidecar(job, c, src)
        if not why:
            return
        reasons.append("%s: %s" % (os.path.basename(src), why))
    if not c.find_whisper():
        raise UserError("No subtitles to work from.",
                        "\n".join(["Built in: none in English that can be read as text."]
                                   + (reasons or ["Subtitle file: none found. Put one next to the movie named like it, "
                                                  "for example %s.srt" % os.path.splitext(job.name)[0]])
                                   + ["From the audio: needs whisper.cpp. " + INSTALL_WHISPER]))
    job.generate = True
    job.track_desc += " and subtitles made from the audio"
    if reasons:
        job.sub_note = "The subtitle file couldn't be used (" + "; ".join(reasons) + "), so subtitles are being made from the audio."
    make_subtitles(job, c)


def scan(job):
    """Get the subtitles and find every swear word in them."""
    c = core()
    choose_subtitles(job, c)
    checkpoint(job)
    job.stage = "Reading the subtitles"
    job.percent = 2.0
    with tempfile.TemporaryDirectory() as tmp:
        srt = job.srt_path or os.path.join(tmp, "subs.srt")
        try:
            track = job.sub_tracks[job.sub_track] if not job.srt_path else None
            if track and track["picture"]:
                srt = os.path.join(APP_DIR, "job-%s-pictures.srt" % job.id)
                def seen(text):
                    checkpoint(job)
                    job.stage = text
                job.stage = "Reading the words in the picture subtitles"
                c.read_picture_subs(job.path, job.sub_track, track["codec"], srt, seen)
                job.srt_path = srt   # saving uses these words instead of reading the pictures again
                job.sub_note = ("The words were read from picture subtitles. A word can be misread now and then, "
                                "so check the muted lines.")
            elif not job.srt_path:
                c.extract_srt(job.path, job.sub_track, srt)
            cues = c.parse_srt(srt)
        except subprocess.CalledProcessError as exc:
            checkpoint(job)
            raise UserError("I couldn't read that subtitle track.",
                            "Remove this movie, add it again, and try a different subtitle track.\n\n"
                            + (exc.stderr or str(exc)))
        except Exception as exc:
            checkpoint(job)
            raise UserError("I couldn't read that subtitle track.",
                            "%s: %s" % (type(exc).__name__, exc))
    checkpoint(job)
    if not cues:
        raise UserError("Those subtitles have no readable lines.",
                        "Remove this movie, add it again, and try different subtitles.")

    if job.cuts:
        try:
            job.cuts = c.fit_cuts(job.cuts, c.media_duration(job.path))
        except ValueError as exc:
            raise UserError("Check the timestamps to cut.", str(exc))
    job.stage = "Finding swear words"
    job.percent = 4.0
    job.settings = c.load_settings()
    job.cue_list = cues
    job.cues = len(cues)
    pattern = c.build_pattern(settings=job.settings)
    job.religious = c.caught_lines(cues, pattern)   # every caught word, for the review step
    for r in job.religious:
        r["text"] = cues[r["i"]][2]
    left = c.left_in(cues, pattern)   # hell, God, Jesus, Christ, dick, cock outside the always-muted phrases
    for r in job.religious:
        r["keep"] = left.get(r["i"], [])
    job.keep = [[r["i"], r["text"], r["keep"]] for r in job.religious if r["keep"]]
    work_out_mutes(job, c, pattern)
    try:
        job.duration = c.media_duration(job.path) or (cues[-1][1] if cues else 0.0)
    except Exception:
        checkpoint(job)
        job.duration = cues[-1][1] if cues else 0.0
    checkpoint(job)


def work_out_mutes(job, c, pattern=None):
    """What gets muted, given the lines the person chose to keep."""
    pattern = pattern or c.build_pattern(settings=job.settings)
    cues = job.cue_list
    keep = c.kept_lines(cues, job.keep)
    hits = c.find_hits(cues, pattern, LEAD_PAD, TAIL_PAD, whole_line=job.settings["whole_line"],
                       line_pad=job.settings["line_pad"], keep=keep)
    # Show the actual word in the interface; never replace it with asterisks.
    job.hits = [[round(start, 2), token] for start, _, token in hits]
    merged = c.merge([(start, end) for start, end, _ in hits])
    job.silenced = sum(end - start for start, end in merged)
    job.mutes = [[round(a, 2), round(b, 2)] for a, b in merged]
    job.lines = [[round(a, 2), c.censor(text, pattern, keep.get(i, False))] for i, (a, b, text) in enumerate(cues)
                 if pattern.search(text, keep.get(i, False))]


def review_job(job, keep):
    """The person decided which caught words to keep: export the movie.
    keep: [[line number, [words to keep]], ...]."""
    with LOCK:
        if job is None or job.status != "review":
            return "That movie isn't waiting for this choice."
        chosen = {}
        for item in keep or []:
            try:
                chosen[int(item[0])] = [str(w).lower() for w in item[1]][:50]
            except (TypeError, ValueError, IndexError):
                pass
        # Saving starts now, so use the folder Settings names now. If it's missing, the choices stay put.
        now = core().load_settings()
        try:
            check_folder(core().output_folder(now, job.path))
        except UserError as exc:
            return exc.message + " " + exc.detail
        job.settings.update(save_to=now["save_to"], save_folder=now["save_folder"])
        job.keep = [[r["i"], r["text"], chosen[r["i"]]] for r in job.religious
                    if chosen.get(r["i"])]
        work_out_mutes(job, core())
        job.export_next = True
        job.status = "queued"
        job.stage = "Waiting to save"
    WAKE.set()
    return ""


def check_folder(folder):
    """The folder the clean copy goes in is there and can be written to."""
    if not os.path.isdir(folder):
        raise UserError("Can't find the folder to save in.",
                        "%s isn't there. If it's on another drive, plug it in, or pick another folder in Settings."
                        % folder)
    if not os.access(folder, os.W_OK):
        raise UserError("Clean Cut can't save in that folder.",
                        "%s doesn't allow new files. Pick another folder in Settings." % folder)


def disk_check(job):
    folder = core().output_folder(job.settings, job.path)
    check_folder(folder)
    size = os.path.getsize(job.path)
    need = size * 1.05 + 300 * 1024 * 1024
    free = shutil.disk_usage(folder).free
    if free < need:
        raise UserError(
            "Not enough free space to save the clean copy.",
            "This movie needs about %s free and this drive has %s. "
            "Free up some room, or pick a folder on a bigger drive in Settings, and try again."
            % (human_gb(need), human_gb(free)))


def explain_failure(tail_text):
    low = tail_text.lower()
    if "no space left" in low:
        return ("Your drive ran out of space while saving.",
                "Free up room about the size of the movie and try again.")
    if "permission denied" in low or "operation not permitted" in low:
        return ("macOS wouldn't let me save there.",
                "Pick another folder in Settings, like Movies or Downloads, and try again.")
    return ("Something went wrong while saving.", "")


def encode(job):
    c = core()
    try:
        duration = c.media_duration(job.path) or 0.0
    except Exception:
        duration = 0.0
    job.stage = "Looking up the movie's name"
    out = c.cleaned_output_path(job.path, ext=job.settings["format"],
                                folder=c.output_folder(job.settings, job.path))
    job.out_path = out
    # The movie uses the settings it was scanned with, even if they're changed meanwhile.
    snap = os.path.join(APP_DIR, "job-%s-settings.json" % job.id)
    c.save_settings(job.settings, snap)
    keep_file = os.path.join(APP_DIR, "job-%s-keep.json" % job.id)
    with open(keep_file, "w", encoding="utf-8") as f:
        json.dump(job.keep, f)
    duration = max(0.0, duration - sum(b - a for a, b in job.cuts))
    checkpoint(job)
    engine = [sys.executable, "--engine"] if FROZEN else [sys.executable, CORE_PATH]
    cmd = engine + [job.path, "-o", out, "--settings", snap,
           "--keep-religious", keep_file,
           "--audio-track", str(job.audio_track),
           "--lead-pad", str(LEAD_PAD), "--tail-pad", str(TAIL_PAD)]
    cmd += ["--srt", job.srt_path] if job.srt_path else ["--subtitle-track", str(job.sub_track)]
    if job.cuts:
        cmd += ["--cut", ",".join("%s-%s" % tuple(c.fmt_ts(t).replace(",", ".") for t in cut) for cut in job.cuts)]
    job.status = "encoding"
    job.stage = "Starting export and preparing subtitle tracks"
    job.percent = 5.0
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    c.keep_awake(proc)
    job.proc = proc
    tail = []
    buf = b""
    fd = proc.stdout.fileno()
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buf += chunk
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()
        for raw in parts:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            if line.startswith("STAGE:"):
                job.stage = line[6:].strip()
                if "Exporting cleaned movie" in job.stage:
                    job.percent = max(job.percent, 5.0)
                continue
            m = TIME_RE.search(line)
            t = None
            if m:
                if not m.group(1):
                    t = int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4))
                    if duration:
                        job.percent = min(99.0, 5.0 + 94.0 * t / duration)
            sp = SPEED_RE.search(line)
            if sp and t is not None and duration:
                speed = float(sp.group(1))
                if speed > 0:
                    job.eta = max(0.0, (duration - t) / speed)
            if not line.startswith("frame="):
                tail.append(line)
                tail = tail[-14:]
    rc = proc.wait()
    job.proc = None
    pics = job.srt_path if job.srt_path and job.srt_path.endswith("-pictures.srt") else None
    for f in (snap, keep_file) + ((pics,) if pics else ()):
        try:
            os.remove(f)
        except OSError:
            pass
    if job.cancel_requested:
        try:
            if os.path.exists(out):
                os.remove(out)
        except OSError:
            pass
        job.status = "cancelled"
        job.eta = None
        return
    if rc == 0 and os.path.isfile(out):
        job.status = "done"
        job.percent = 100.0
        job.eta = None
        notify("Clean Cut", "Your clean copy of %s is ready." % job.name)
        return
    msg, hint = explain_failure("\n".join(tail))
    fail(job, msg, (hint + "\n\n" if hint else "") + "\n".join(tail[-6:]))


def kill_tree(pid):
    """Windows: stop a program and everything it started."""
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


def stop_process(proc):
    """Stop the wrapper script AND the ffmpeg it started."""
    if IS_WIN:
        kill_tree(proc.pid)
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            pass


def run_job(job):
    job.started_at = job.started_at or time.time()
    exporting = job.export_next
    job.export_next = False
    job.status = "encoding" if exporting else "scanning"
    job.stage = "Starting the export" if exporting else "Starting movie inspection"
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return fail(job, "ffmpeg isn't installed yet.",
                    INSTALL_FFMPEG)
    if not FROZEN and not os.path.isfile(CORE_PATH):
        return fail(job, "mute_profanity_v3_fixed.py is missing from the app.",
                    "Rebuild the app by double-clicking Build Clean Cut.command.")

    def watch(proc):   # every program the scan starts can be stopped by Cancel
        job.proc = proc
        if proc is not None and job.cancel_requested:
            stop_process(proc)
    c = core()
    c.watch_processes(watch)
    try:
        if not exporting:
            # Say so now if the save folder is missing, not after a long listen.
            check_folder(c.output_folder(c.load_settings(), job.path))
            scan(job)
            checkpoint(job)
            if job.religious and not job.opts.get("preview"):
                job.status = "review"
                job.stage = "Check the words Clean Cut caught"
                return
        if not job.hits and not job.cuts:
            job.nothing = True
            job.status = "done"
            return
        if job.opts.get("preview"):
            job.preview = True
            job.status = "done"
            return
        disk_check(job)
        checkpoint(job)
        encode(job)
    except Cancelled:
        job.status = "cancelled"
        job.eta = None
    except UserError as e:
        if job.cancel_requested:
            job.status = "cancelled"
        else:
            fail(job, e.message, e.detail)
    except Exception as e:
        if job.cancel_requested:
            job.status = "cancelled"
        else:
            fail(job, "Something unexpected happened.", "%s: %s" % (type(e).__name__, e))
    finally:
        c.watch_processes(None)
        job.proc = None


def worker():
    while True:
        job = None
        with LOCK:
            for j in JOBS:
                if j.status == "queued" and not j.cancel_requested:
                    job = j
                    break
        if job is None:
            WAKE.wait(1.0)
            WAKE.clear()
            continue
        try:
            run_job(job)
        except Exception as e:
            fail(job, "Something unexpected happened.", str(e))


# --------------------------------------------------------------------------
# Finding files that were dragged into the page (browsers only share name + size)
# --------------------------------------------------------------------------
def nfc(s):
    return unicodedata.normalize("NFC", s)


def find_file(name, size):
    target = nfc(name)
    found = []
    try:
        if IS_WIN:
            raise OSError("no Spotlight on Windows")
        out = subprocess.run(["mdfind", "-name", name], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True,
                             timeout=8).stdout
        for line in out.splitlines():
            try:
                if nfc(os.path.basename(line)) == target and os.path.isfile(line) \
                        and os.path.getsize(line) == size:
                    found.append(line)
            except OSError:
                pass
    except Exception:
        pass
    if not found:
        deadline = time.time() + 6
        home = os.path.expanduser("~")
        roots = [os.path.join(home, d) for d in ("Downloads", "Movies", "Videos", "Desktop", "Documents")]
        if IS_WIN:
            roots += [os.path.join(home, "OneDrive", d) for d in ("Desktop", "Documents", "Videos")]
            roots += ["%s:\\" % d for d in "DEFGHIJ" if os.path.isdir("%s:\\" % d)]
        else:
            roots.append("/Volumes")
        for root in roots:
            if not os.path.isdir(root):
                continue
            base = root.rstrip(os.sep).count(os.sep)
            for dp, dns, fns in os.walk(root):
                if time.time() > deadline:
                    break
                if dp.count(os.sep) - base >= 4:
                    dns[:] = []
                dns[:] = [d for d in dns if not d.startswith(".")]
                for fn in fns:
                    if nfc(fn) == target:
                        p = os.path.join(dp, fn)
                        try:
                            if os.path.getsize(p) == size:
                                found.append(p)
                        except OSError:
                            pass
            if found:
                break
    if not found:
        return None
    return max(found, key=lambda p: os.path.getmtime(p))


def _win_pick(title, folder, multiple, kinds):
    """Windows: the standard Open dialog, in front of the browser."""
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        ask = filedialog.askopenfilenames if multiple else filedialog.askopenfilename
        got = ask(parent=root, title=title, initialdir=folder or None, filetypes=kinds)
    finally:
        root.destroy()
    if not got:
        return []
    return [os.path.normpath(p) for p in (got if multiple else [got])]


def choose_sub_file(folder):
    if IS_WIN:
        try:
            got = _win_pick("Choose the subtitle file", folder, False,
                            [("Subtitle files", "*.srt *.vtt *.ass *.ssa"), ("All files", "*.*")])
        except Exception:
            return ""
        path = got[0] if got else ""
        return path if path.lower().endswith((".srt", ".vtt", ".ass", ".ssa")) and os.path.isfile(path) else ""
    lines = [
        'tell current application to activate',
        'set f to choose file with prompt "Choose the subtitle file (.srt, .vtt, .ass)" '
        'default location (POSIX file "%s")' % folder.replace('"', ''),
        'return POSIX path of f',
    ]
    args = ["osascript"]
    for ln in lines:
        args += ["-e", ln]
    try:
        r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True)
    except Exception:
        return ""
    path = r.stdout.strip() if r.returncode == 0 else ""
    return path if path.lower().endswith((".srt", ".vtt", ".ass", ".ssa")) and os.path.isfile(path) else ""


def choose_folder(start=""):
    """Ask for the folder clean copies go in. "" if the person cancels."""
    start = start if os.path.isdir(start) else os.path.expanduser("~")
    if IS_WIN:
        try:
            import tkinter
            from tkinter import filedialog
            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                got = filedialog.askdirectory(parent=root, title="Choose where to save clean movies", initialdir=start)
            finally:
                root.destroy()
        except Exception:
            return ""
        return os.path.normpath(got) if got else ""
    # The starting folder goes in as an argument, so any name is safe.
    lines = [
        'on run argv',
        'tell current application to activate',
        'set f to choose folder with prompt "Choose where to save clean movies" '
        'default location (POSIX file (item 1 of argv))',
        'return POSIX path of f',
        'end run',
    ]
    args = ["osascript"]
    for ln in lines:
        args += ["-e", ln]
    try:
        r = subprocess.run(args + [start], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True)
    except Exception:
        return ""
    path = r.stdout.rstrip("\n") if r.returncode == 0 else ""
    return os.path.normpath(path) if os.path.isdir(path) else ""


def choose_files():
    if IS_WIN:
        try:
            return _win_pick("Choose the movie(s) to clean", os.path.expanduser("~"), True,
                             [("Movies", "*.mp4 *.mkv *.m4v *.mov *.avi *.webm"), ("All files", "*.*")])
        except Exception:
            return []
    lines = [
        'tell current application to activate',
        'set theFiles to choose file with prompt "Choose the movie(s) to clean" '
        'with multiple selections allowed',
        'set out to ""',
        'repeat with i from 1 to (count of theFiles)',
        'set out to out & POSIX path of (item i of theFiles) & linefeed',
        'end repeat',
        'return out',
    ]
    args = ["osascript"]
    for ln in lines:
        args += ["-e", ln]
    try:
        r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    return [ln for ln in r.stdout.split("\n") if ln.strip()]


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "MovieMuter"

    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    def _host_ok(self):
        host = self.headers.get("Host", "")
        return host in ("127.0.0.1:%d" % PORT[0], "localhost:%d" % PORT[0])

    def _authed(self):
        tok = self.headers.get("X-Token")
        if not tok:
            tok = parse_qs(urlparse(self.path).query).get("t", [""])[0]
        try:
            return secrets.compare_digest(tok, TOKEN)
        except TypeError:
            return False

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, page().replace("__TOKEN__", TOKEN), "text/html")
        if path == "/api/state":
            if not self._authed():
                return self._json({"error": "auth"}, 403)
            idle = time.time() - CLIENT_SEEN[0]
            CLIENT_SEEN[0] = time.time()
            BYE[0] = 0.0
            with LOCK:
                jobs = [j.public() for j in JOBS]
            return self._json({
                "jobs": jobs,
                "ffmpeg_ok": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
                "whisper_ok": bool(core().find_whisper()) if FROZEN or os.path.isfile(CORE_PATH) else False,
                "client_idle": idle,
                "defaults": LAST_OPTS[0],
                "version": VERSION,
                "here": HERE,
            })
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        if not self._authed():
            return self._json({"error": "auth"}, 403)
        path = urlparse(self.path).path
        body = self._body()
        opts = dict(DEFAULT_OPTS)
        opts.update(body.get("opts") or {})

        if path == "/api/bye":
            BYE[0] = time.time()
            return self._json({"ok": True})
        if path == "/api/choose":
            paths = choose_files()
            return self._json({"added": len(add_jobs(paths, opts))})
        if path == "/api/resolve":
            paths, missing = [], []
            for f in body.get("files") or []:
                p = find_file(str(f.get("name", "")), int(f.get("size", -1)))
                if p:
                    paths.append(p)
                else:
                    missing.append(f.get("name", ""))
            added = add_jobs(paths, opts)
            return self._json({"added": len(added), "missing": missing})
        if path == "/api/add":
            added = add_jobs(body.get("paths") or [], LAST_OPTS[0])
            return self._json({"added": len(added)})
        if path == "/api/settings":
            c = core()
            if "settings" in body:
                return self._json({"ok": True, "settings": c.save_settings(body["settings"])})
            return self._json({
                "settings": c.load_settings(),
                "defaults": c.clean_settings({}),
                "words": [{"id": r, "word": w, "note": n} for r, w, n in c.WORD_LABELS],
            })
        if path == "/api/folder":
            picked = choose_folder(core().load_settings()["save_folder"])
            if picked and not os.access(picked, os.W_OK):
                return self._json({"folder": "", "error": "Clean Cut can't save in that folder. Pick another."})
            return self._json({"folder": picked})
        if path == "/api/review":
            err = review_job(find_job(body.get("id")), body.get("keep"))
            return self._json({"ok": not err, "error": err})
        if path == "/api/subfile":
            job = find_job(body.get("id"))
            if job is None or job.status != "choose":
                return self._json({"ok": False, "error": "That movie isn't waiting for a choice."})
            picked = choose_sub_file(os.path.dirname(job.path))
            if not picked:
                return self._json({"ok": False})
            return self._json({"ok": True, "option": add_sub_file(job, picked)})
        if path == "/api/start":
            err = start_job(find_job(body.get("id")), body.get("audio"), body.get("sub"), body.get("cuts") or "")
            return self._json({"ok": not err, "error": err})
        if path == "/api/cancel":
            job = find_job(body.get("id"))
            if job:
                with LOCK:
                    job.cancel_requested = True
                    if job.status in ("probing", "queued", "choose", "review"):
                        job.status = "cancelled"
                    elif job.status in ("scanning", "encoding"):
                        job.stage = "Stopping"
                    proc = job.proc
                if proc is not None:
                    stop_process(proc)
            return self._json({"ok": True})
        if path in ("/api/reveal", "/api/play"):
            job = find_job(body.get("id"))
            if job:
                target = job.out_path if job.out_path and os.path.exists(job.out_path) else job.path
                try:
                    if IS_WIN and path == "/api/reveal":
                        subprocess.Popen('explorer /select,"%s"' % target)
                    elif IS_WIN:
                        os.startfile(target)
                    else:
                        cmd = ["open", "-R", target] if path == "/api/reveal" else ["open", target]
                        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    pass
            return self._json({"ok": True})
        if path == "/api/remove":
            with LOCK:
                JOBS[:] = [j for j in JOBS
                           if not (j.id == body.get("id") and j.status not in BUSY)]
            return self._json({"ok": True})
        if path == "/api/clear":
            with LOCK:
                JOBS[:] = [j for j in JOBS if j.status in BUSY]
            return self._json({"ok": True})
        return self._json({"error": "unknown"}, 404)


def page():
    """The page, worded for Windows when running there."""
    if not IS_WIN:
        return PAGE
    out = PAGE
    for a, b in (("Show in Finder", "Show in folder"), ("Runs on your Mac", "Runs on your PC"),
                 ("runs on your Mac", "runs on your PC"), ("your Mac's built-in", "Windows' built-in"),
                 ("Open Terminal and run <code>brew install ffmpeg</code>, then try again.", "Reinstall Clean Cut, then try again."),
                 (" It needs whisper.cpp first: open Terminal and run brew install whisper-cpp.", " It needs whisper.cpp first: reinstall Clean Cut.")):
        out = out.replace(a, b)
    return out


def reaper(server):
    """Quit when the window is closed and nothing is running."""
    while True:
        time.sleep(3)
        now = time.time()
        with LOCK:
            busy = any(j.status in ACTIVE for j in JOBS)
        if busy:
            continue
        gone = BYE[0] and now - BYE[0] > 20
        quiet = now - CLIENT_SEEN[0] > 180 and now - START > 180
        if gone or quiet:
            server.shutdown()
            return


# --------------------------------------------------------------------------
# Start-up (and handing new files to an already-running copy)
# --------------------------------------------------------------------------
def read_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def call_running(st, path, body=None):
    url = "http://127.0.0.1:%d%s" % (st["port"], path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"X-Token": st["token"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=2) as r:
        return json.loads(r.read().decode("utf-8"))


def main(argv):
    global TOKEN
    paths = [a for a in argv if not a.startswith("-")]
    try:
        os.makedirs(APP_DIR)
    except OSError:
        pass

    st = read_state()
    if st:
        try:
            state = call_running(st, "/api/state")
            stale = state.get("version") != VERSION or state.get("here") != HERE
            if stale and not any(j.get("status") in BUSY for j in state.get("jobs", [])):
                # An older Clean Cut is still running (maybe from a deleted/rebuilt app).
                # Shut it down and start fresh instead of giving it the movie.
                try:
                    if IS_WIN:
                        kill_tree(int(st.get("pid")))
                    else:
                        os.kill(int(st.get("pid")), signal.SIGTERM)
                except (OSError, TypeError, ValueError):
                    pass
                try:
                    os.remove(STATE_FILE)
                except OSError:
                    pass
                time.sleep(0.6)
                raise RuntimeError("replaced stale server")
            if paths:
                call_running(st, "/api/add", {"paths": paths})
            if state.get("client_idle", 99) > 5 and not os.environ.get("MOVIE_MUTER_NO_BROWSER"):
                webbrowser.open("http://127.0.0.1:%d/" % st["port"])
            return 0
        except Exception:
            pass  # stale file: start fresh

    TOKEN = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    PORT[0] = server.server_address[1]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"port": PORT[0], "token": TOKEN, "pid": os.getpid()}, f)

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=reaper, args=(server,), daemon=True).start()
    if paths:
        add_jobs(paths, DEFAULT_OPTS)
    if not os.environ.get("MOVIE_MUTER_NO_BROWSER"):
        webbrowser.open("http://127.0.0.1:%d/" % PORT[0])
    try:
        server.serve_forever()
    finally:
        cur = read_state()
        if cur and cur.get("token") == TOKEN:
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass
    return 0


# --------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clean Cut</title>
<style>
:root{
  --night:#0E1528; --screen:#18223D; --screen-hi:#212D4D; --rule:#2C3A60;
  --ink:#EEF2FB; --dim:#93A0C2; --cut:#3D8BFF; --bad:#FF7A85;
  --display:"Avenir Next Condensed","Avenir Next",-apple-system,sans-serif;
  --body:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;
  color-scheme:dark;
}
*{box-sizing:border-box}
html,body{margin:0}
body{background:var(--night);color:var(--ink);font:15px/1.5 var(--body);-webkit-font-smoothing:antialiased;min-height:100vh}
main{max-width:780px;margin:0 auto;padding:36px 24px 64px}
button,select{font:inherit;color:inherit}
[hidden]{display:none !important}
:focus-visible{outline:2px solid var(--cut);outline-offset:3px;border-radius:6px}

.top{display:flex;align-items:center;gap:14px;margin-bottom:28px}
.top img{width:44px;height:44px;border-radius:11px;display:block}
.word{font:800 26px/1 var(--display);letter-spacing:.01em;margin:0}
.word b{color:var(--cut);font-weight:800}
.top p{margin:2px 0 0;color:var(--dim);font-size:13.5px}

.banner{border-radius:10px;padding:12px 16px;margin-bottom:16px;background:var(--screen);box-shadow:inset 3px 0 0 var(--bad)}
.banner code{background:var(--night);padding:1px 6px;border-radius:5px}

/* the drop zone is a movie screen with a subtitle */
.screen{position:relative;aspect-ratio:16/7;border-radius:14px;
  background:radial-gradient(120% 90% at 50% 0%, var(--screen-hi), var(--screen) 70%);
  border:1px solid var(--rule);display:flex;flex-direction:column;align-items:center;justify-content:flex-end;
  padding:0 24px 34px;overflow:hidden;transition:border-color .2s, transform .2s, aspect-ratio .3s}
.screen::before{content:"";position:absolute;inset:0;pointer-events:none;
  background:repeating-linear-gradient(90deg, transparent 0 22px, rgba(255,255,255,.018) 22px 23px)}
body.dragging .screen{border-color:var(--cut);transform:scale(1.01)}
body.has-jobs .screen{aspect-ratio:auto;padding:26px 24px}
body.has-jobs .screen .icon{display:none}
.screen .icon{position:absolute;top:30%;left:50%;translate:-50% -50%;width:72px;height:72px;color:var(--dim);opacity:.45;
  fill:none;stroke:currentColor;stroke-width:1.4;stroke-linecap:round;stroke-linejoin:round}
.sub{position:relative;font:700 clamp(22px,3.6vw,32px)/1.2 var(--body);text-align:center;color:#fff;
  text-shadow:0 2px 0 #000,0 0 6px rgba(0,0,0,.8);margin:0 0 6px}
body.has-jobs .sub{font-size:22px}
.sub-2{position:relative;color:var(--dim);font-size:14px;margin:0 0 18px;text-align:center}
.btn{border:0;border-radius:999px;padding:10px 20px;font-weight:650;cursor:pointer;background:var(--ink);color:var(--night);position:relative}
.btn:hover{background:#fff}
.btn:disabled{opacity:.6;cursor:default}
.btn.quiet{background:transparent;color:var(--ink);box-shadow:inset 0 0 0 1px var(--rule)}
.btn.quiet:hover{background:var(--screen-hi)}
.btn.blue{background:var(--cut);color:#fff}
.btn.blue:hover{background:#5A9CFF}

.head{display:flex;justify-content:space-between;align-items:baseline;margin:40px 0 12px}
.head h2{font:700 20px var(--display);margin:0}
.link{background:none;border:0;color:var(--dim);cursor:pointer;padding:0}
.link:hover{color:var(--ink)}

.job{border-top:1px solid var(--rule);padding:22px 0 24px}
.job-top{display:flex;justify-content:space-between;gap:16px;align-items:baseline}
.title{font:700 22px/1.2 var(--display);margin:0;overflow-wrap:anywhere}
.state{font-size:13.5px;color:var(--dim);white-space:nowrap;font-variant-numeric:tabular-nums}
.job[data-status="done"] .state{color:var(--ink)}
.job[data-status="failed"] .state{color:var(--bad)}
.note{color:var(--dim);margin:6px 0 0;font-size:14px}
.note.bad{color:var(--ink)}

/* the timeline: the whole movie, with red marks where it goes quiet */
.reel{position:relative;height:34px;margin:18px 0 8px;border-radius:6px;background:var(--screen);overflow:hidden}
.reel .fill{position:absolute;inset:0 auto 0 0;background:var(--screen-hi);transition:width .6s linear}
.reel .playhead{position:absolute;top:0;bottom:0;width:2px;margin-left:-1px;background:var(--cut);box-shadow:0 0 10px var(--cut);transition:left .6s linear}
.reel i{position:absolute;top:7px;bottom:7px;min-width:3px;border-radius:2px;background:var(--bad)}
.reel.scanning .fill{width:30%;animation:scan 1.4s ease-in-out infinite alternate}
@keyframes scan{from{transform:translateX(-100%)}to{transform:translateX(330%)}}
.scale{display:flex;justify-content:space-between;gap:12px;color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums}

.lines-box summary{cursor:pointer;color:var(--dim);margin-top:14px;font-size:14px}
.lines-box summary:hover{color:var(--ink)}
.lines{list-style:none;margin:12px 0 0;padding:0;display:grid;gap:2px;max-height:340px;overflow:auto}
.lines li{display:grid;grid-template-columns:64px 1fr;gap:12px;padding:8px 12px;border-radius:8px;background:var(--screen)}
.lines time{color:var(--dim);font-size:13px;font-variant-numeric:tabular-nums;padding-top:2px}
.lines span{font-weight:600}
.lines mark{background:none;color:var(--bad);letter-spacing:.08em}
.tech summary{cursor:pointer;color:var(--dim);margin-top:12px;font-size:13px}
.tech pre{white-space:pre-wrap;font-size:12px;color:var(--dim);background:var(--screen);padding:12px;border-radius:8px;max-height:220px;overflow:auto}

.pick{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:16px}
.pick .gen-hint{grid-column:1/-1;margin:0}
.pick label{display:grid;gap:6px;font-size:13.5px;color:var(--dim);min-width:0}
select{appearance:none;width:100%;background:var(--screen) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8'%3E%3Cpath d='M1 1l5 5 5-5' stroke='%2393A0C2' stroke-width='1.6' fill='none'/%3E%3C/svg%3E") no-repeat right 12px center;
  border:1px solid var(--rule);border-radius:10px;padding:10px 34px 10px 12px;color:var(--ink);text-overflow:ellipsis}
.acts{display:flex;gap:10px;margin-top:18px;flex-wrap:wrap}
.acts:empty{display:none}
.foot{margin-top:44px;color:var(--dim);font-size:13px}
/* ---- review of caught words ---- */
.cuts{grid-column:1/-1;border-top:1px solid var(--rule);padding-top:14px}
.cuts summary{cursor:pointer;font-weight:600;font-size:14.5px}
.cuts textarea{width:100%;box-sizing:border-box;min-height:84px;margin:4px 0 8px;padding:10px 12px;border-radius:10px;border:1px solid var(--rule);
  background:var(--night);color:var(--ink);font:500 15px/1.6 ui-monospace,Menlo,monospace;resize:vertical}
.cuts textarea:focus-visible{outline:2px solid var(--cut);outline-offset:1px}
.cuts .note{margin:8px 0}
.rv-group{font-weight:650;font-size:14px;color:var(--ink);margin:16px 0 2px}
.review{margin-top:16px;border:1px solid var(--rule);border-radius:14px;padding:16px 18px;background:var(--screen)}
.rv-head{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap}
.rv-head b{font-family:var(--display);font-size:20px;font-weight:700}
.rv-note{color:var(--dim);font-size:13.5px;margin:4px 0 10px}
.rv-list{list-style:none;margin:0;padding:0;max-height:420px;overflow:auto}
.rv-list li{display:grid;grid-template-columns:58px 1fr auto;gap:12px;align-items:center;padding:10px 4px;border-top:1px solid var(--rule)}
.rv-list li:first-child{border-top:0}
.rv-list time{color:var(--dim);font-size:13px;font-variant-numeric:tabular-nums}
.rv-line{font-weight:600}
.rv-chips{display:flex;flex-wrap:wrap;gap:8px;margin:2px 0 12px}
.rv-chip{display:inline-flex;align-items:baseline;gap:6px;border:0;border-radius:999px;padding:6px 12px;cursor:pointer;font:inherit;font-weight:650;
  background:rgba(255,107,107,.14);color:var(--bad);box-shadow:inset 0 0 0 1px rgba(255,107,107,.35);transition:background .15s,color .15s}
.rv-chip small{font-size:12px;opacity:.75;font-weight:600}
.rv-chip[data-state="keep"]{background:rgba(61,139,255,.16);color:var(--cut);box-shadow:inset 0 0 0 1px rgba(61,139,255,.45)}
.rv-chip[data-state="some"]{background:var(--screen-hi);color:var(--ink);box-shadow:inset 0 0 0 1px var(--rule)}
.rv-list li{grid-template-columns:58px 1fr}
.rv-word{font:inherit;font-weight:700;border:0;cursor:pointer;padding:1px 7px;margin:0 1px;border-radius:7px;
  background:rgba(255,107,107,.16);color:var(--bad);letter-spacing:.02em;transition:background .15s,color .15s,transform .1s}
.rv-word:hover{transform:translateY(-1px)}
.rv-word[data-keep="true"]{background:rgba(61,139,255,.18);color:var(--cut);text-decoration:none}
.rv-word:focus-visible{outline:2px solid var(--cut);outline-offset:2px}
.rv-list small{display:block;color:var(--dim);font-size:12px;margin-top:3px}

/* ---- settings ---- */
.top .gear{margin-left:auto;display:inline-flex;align-items:center;gap:8px;padding:9px 16px}
.gear svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round}
body.in-settings #drop, body.in-settings #listHead, body.in-settings #jobs, body.in-settings .foot, body.in-settings .banner, body.in-settings .gear{display:none !important}
.settings{animation:rise .25s ease-out}
@keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.set-top{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:18px}
.set-top h2{font-family:var(--display);font-size:40px;line-height:1;margin:0;letter-spacing:-.01em;font-weight:700}
.set-top p{margin:6px 0 0;color:var(--dim);font-size:14px}
.card{background:var(--screen);border:1px solid var(--rule);border-radius:16px;padding:20px 22px;margin-bottom:16px}
.card-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px}
.card h3{font-family:var(--display);font-size:22px;margin:0;font-weight:700;letter-spacing:.01em}
.card-note{color:var(--dim);font-size:14px;margin:6px 0 10px;line-height:1.5}
.bulk{display:flex;gap:14px}
.rows{display:grid;grid-template-columns:1fr 1fr;column-gap:22px}
.row{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:11px 0;border-top:1px solid var(--rule)}
.rows .row:nth-child(-n+2){border-top:0}
.row > div:first-child{min-width:0}
.row b{display:block;font-weight:650}
.row small{display:block;color:var(--dim);font-size:12.5px;margin-top:2px;line-height:1.4}
.row q{display:block;color:var(--dim);font-size:13px;margin-top:3px;font-style:italic;quotes:"\201C" "\201D"}
.group-name{font-size:12px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--dim);margin:18px 0 2px}
.group-name:first-child{margin-top:4px}
.seg{display:inline-flex;flex:none;background:var(--night);border-radius:999px;padding:3px;gap:2px}
.seg button{border:0;background:transparent;color:var(--dim);font:inherit;font-size:13px;font-weight:650;padding:6px 13px;border-radius:999px;cursor:pointer;transition:background .15s,color .15s}
.seg button:hover{color:var(--ink)}
.seg button[aria-pressed="true"]{background:var(--cut);color:#fff}
.seg button.mute[aria-pressed="true"]{background:var(--bad);color:#2A0A0E}
.switch{position:relative;flex:none;width:46px;height:28px}
.switch input{position:absolute;opacity:0;inset:0;margin:0;cursor:pointer}
.switch span{position:absolute;inset:0;border-radius:999px;background:var(--night);border:1px solid var(--rule);transition:background .15s;pointer-events:none}
.switch span::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:var(--dim);transition:transform .15s,background .15s}
.switch input:checked + span{background:var(--cut);border-color:var(--cut)}
.switch input:checked + span::after{transform:translateX(18px);background:#fff}
.switch input:focus-visible + span{outline:2px solid var(--cut);outline-offset:2px}
.field{width:100%;background:var(--night);border:1px solid var(--rule);border-radius:10px;padding:11px 13px;color:var(--ink);font:inherit}
.field:focus{outline:2px solid var(--cut);outline-offset:1px}
.slider{display:flex;align-items:center;gap:12px;flex:none}
.slider input{width:150px;accent-color:var(--cut)}
.slider output{min-width:52px;text-align:right;font-variant-numeric:tabular-nums;font-weight:650}
.reset-line{text-align:center;margin:8px 0 0}
@media (max-width:640px){ .rows{grid-template-columns:1fr} .rows .row:nth-child(2){border-top:1px solid var(--rule)} .row{flex-wrap:wrap} }
@media (max-width:560px){ .pick{grid-template-columns:1fr} .screen{aspect-ratio:4/3} }
@media (prefers-reduced-motion:reduce){ *{transition:none !important;animation:none !important} }
</style>
</head>
<body>
<main>
  <header class="top">
    <img alt="" src="data:image/png;base64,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">
    <div><h1 class="word">Clean <b>Cut</b></h1><p>Mutes the swearing. Keeps the movie.</p></div>
    <button class="btn quiet gear" id="openSettings" aria-label="Settings"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h10M18 7h2M4 17h4M12 17h8"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="17" r="2"/></svg><span>Settings</span></button>
  </header>

  <section class="settings" id="settingsView" hidden aria-labelledby="setTitle">
    <div class="set-top">
      <div><h2 id="setTitle">Settings</h2><p>Changes save as you go and apply to the next movie you clean.</p></div>
      <button class="btn blue" id="closeSettings">Done</button>
    </div>

    <div class="card">
      <div class="card-head"><h3>Words to mute</h3></div>
      <p class="card-note" id="wordsNote">Every swear word is muted. Hell, God, Jesus, Christ, d**k and c**k are left in for you to check after each scan, except in &ldquo;what the hell&rdquo; (or who, where, when, why, how), &ldquo;my God&rdquo;, &ldquo;oh God&rdquo; and &ldquo;a d**k&rdquo;, which are always muted.</p>
      <button class="btn quiet" type="button" id="toggleWords">Show the word list</button>
      <div id="wordList" hidden>
        <div class="bulk" style="margin:14px 0 4px"><button class="link" data-bulk="words:mute">Mute all</button><button class="link" data-bulk="words:allow">Allow all</button></div>
        <div class="rows" id="wordRows"></div>
      </div>
    </div>

    <div class="card">
      <div class="card-head"><h3>More words to mute</h3></div>
      <p class="card-note">Separate words with commas. Each also catches -s, -ed, -ing and -er endings.</p>
      <input class="field" id="extraWords" placeholder="for example: heck, gosh, shut up" spellcheck="false">
    </div>

    <div class="card">
      <div class="card-head"><h3>How it mutes</h3></div>
      <div class="row">
        <div><b>What goes silent</b><small>The whole line never misses a word. Just the word keeps more dialogue but can let a bit slip through.</small></div>
        <div class="seg" id="segLine"><button data-v="line">Whole line</button><button data-v="word">Just the word</button></div>
      </div>
      <div class="row" id="padRow">
        <div><b>Extra silence around a line</b><small>Added before and after each muted line.</small></div>
        <div class="slider"><input type="range" id="linePad" min="0" max="1.5" step="0.05"><output id="padOut"></output></div>
      </div>
    </div>

    <div class="card">
      <div class="card-head"><h3>Saved movie</h3></div>
      <div class="row">
        <div><b>File type</b><small>MKV plays in VLC, IINA, Infuse, Plex and most TVs. MP4 also plays in QuickTime and on iPhone and iPad.</small></div>
        <div class="seg" id="segFormat"><button data-v="mkv">MKV</button><button data-v="mp4">MP4</button></div>
      </div>
      <div class="row">
        <div><b>Where to save it</b><small id="saveNote"></small></div>
        <div class="seg" id="segSave" role="group" aria-label="Where to save it"><button data-v="source">Same folder as the movie</button><button data-v="folder">A folder I pick</button></div>
      </div>
      <div class="row" id="folderRow">
        <div><b>Save folder</b><small id="folderPath" style="overflow-wrap:anywhere"></small></div>
        <button class="btn quiet" type="button" id="pickFolder">Change folder</button>
      </div>
    </div>

    <p class="reset-line"><button class="link" id="resetSettings">Reset everything to the defaults</button></p>
  </section>

  <div class="banner" id="ffbanner" hidden><b>ffmpeg isn&rsquo;t installed.</b> Open Terminal and run <code>brew install ffmpeg</code>, then try again.</div>
  <div class="banner" id="offline" hidden><b>Clean Cut has closed.</b> Open the Clean Cut app again to keep going.</div>

  <section class="screen" id="drop" aria-label="Drop a movie here">
    <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v14M17 5v14M3 9h4M3 15h4M17 9h4M17 15h4"/></svg>
    <p class="sub" id="dropTitle">Drop a movie here</p>
    <p class="sub-2">MP4 or MKV. No subtitles? Clean Cut can make them from the audio. Your original file is never changed.</p>
    <button class="btn" id="choose">Choose a movie</button>
  </section>

  <div class="head" id="listHead" hidden><h2>Your movies</h2><button class="link" id="clear">Clear finished</button></div>
  <section id="jobs"></section>

  <p class="foot">Runs on your Mac. Nothing is uploaded.</p>
</main>
<div class="toast" id="toast" role="status" aria-live="polite"></div>
<script>
(function(){
var TOKEN = "__TOKEN__";
function $(s){ return document.querySelector(s); }
function api(path, body){
  var o = {headers:{"X-Token":TOKEN,"Content-Type":"application/json"}};
  if(body !== undefined){ o.method = "POST"; o.body = JSON.stringify(body); }
  return fetch(path, o).then(function(r){ if(!r.ok) throw new Error("http " + r.status); return r.json(); });
}
var opts = {preview:false};
var WHISPER_OK = true;

function pad(n){ return (n < 10 ? "0" : "") + n; }
function clock(s){ s = Math.max(0, Math.round(s)); var h = Math.floor(s/3600), m = Math.floor(s%3600/60), x = s%60;
  return (h ? h + ":" + pad(m) : m) + ":" + pad(x); }
function secs(s){ s = Math.round(s); if(s < 60) return s + (s === 1 ? " second" : " seconds"); var m = Math.floor(s/60), r = s%60;
  return m + (m === 1 ? " minute" : " minutes") + (r ? " " + r + "s" : ""); }
function eta(s){ if(s == null) return ""; if(s < 45) return "under a minute left"; return "about " + Math.round(s/60) + " min left"; }
function plural(n, one, many){ return n + " " + (n === 1 ? one : many); }
var toastTimer;
function toast(msg, bad){
  var t = $("#toast"); t.textContent = msg; t.className = "toast show" + (bad ? " bad" : "");
  clearTimeout(toastTimer); toastTimer = setTimeout(function(){ t.className = "toast"; }, 5200);
}

var nodes = {};
var STATE = {probing:"Reading tracks", choose:"Pick tracks", review:"Your call", queued:"Waiting", scanning:"Reading subtitles",
  encoding:"Cleaning", done:"Done", failed:"Couldn’t clean", cancelled:"Stopped"};

function create(j){
  var root = document.createElement("article");
  root.className = "job"; root.setAttribute("data-id", j.id);
  root.innerHTML =
    '<div class="job-top"><h3 class="title"></h3><span class="state"></span></div>' +
    '<p class="note"></p>' +
    '<div class="pick" hidden></div>' +
    '<div class="review" hidden></div>' +
    '<div class="reel" hidden><div class="fill"></div><div class="marks"></div><div class="playhead" hidden></div></div>' +
    '<div class="scale" hidden><span class="s0">0:00</span><span class="s1"></span><span class="s2"></span></div>' +
    '<p class="note done-note" hidden></p>' +
    '<details class="lines-box" hidden><summary></summary><ul class="lines"></ul></details>' +
    '<details class="tech" hidden><summary>Technical details</summary><pre></pre></details>' +
    '<div class="acts"></div>';
  var q = function(s){ return root.querySelector(s); };
  return {root:root, title:q(".title"), state:q(".state"), note:q(".note"), pick:q(".pick"), review:q(".review"), reviewBuilt:false,
    reel:q(".reel"), fill:q(".fill"), marks:q(".marks"), playhead:q(".playhead"),
    scale:q(".scale"), s1:q(".s1"), s2:q(".s2"), doneNote:q(".done-note"),
    linesBox:q(".lines-box"), linesSum:q(".lines-box summary"), lines:q(".lines"),
    tech:q(".tech"), techPre:q(".tech pre"), acts:q(".acts"),
    pickBuilt:false, lastStatus:null, lastMarks:-1, lastLines:-1};
}

function setActions(n, j){
  var html = "";
  if(j.status === "choose"){
    html = '<button class="btn blue" data-act="start">Clean this movie</button><button class="btn quiet" data-act="cancel">Cancel</button>';
  }else if(j.status === "review"){
    html = '<button class="btn blue" data-act="review">Save the clean copy</button><button class="btn quiet" data-act="cancel">Cancel</button>';
  }else if(["probing","queued","scanning","encoding"].indexOf(j.status) !== -1){
    html = '<button class="btn quiet" data-act="cancel">Cancel</button>';
  }else if(j.status === "done" && !j.preview && !j.nothing){
    html = '<button class="btn blue" data-act="play">Play</button><button class="btn quiet" data-act="reveal">Show in Finder</button>';
  }else{
    html = '<button class="btn quiet" data-act="remove">Remove</button>';
  }
  n.acts.innerHTML = html;
}

function plainLabel(label){ return String(label).replace(/^\d+\.\s*/, "").replace(/\s·\s/g, ", "); }

function buildPicker(n, j){
  n.pick.innerHTML = "";
  function field(label, cls, options, def){
    var wrap = document.createElement("label");
    var cap = document.createElement("span"); cap.textContent = label;
    var sel = document.createElement("select"); sel.className = cls;
    options.forEach(function(o){
      var op = document.createElement("option");
      op.value = o.i; op.textContent = plainLabel(o.label);
      if(o.usable === false) op.disabled = true;
      if(o.i === def) op.selected = true;
      sel.appendChild(op);
    });
    wrap.appendChild(cap); wrap.appendChild(sel); n.pick.appendChild(wrap);
  }
  field("Audio", "pick-audio", j.audio_options, j.audio_default);
  field("Subtitles", "pick-sub", j.sub_options, j.sub_default);
  var hint = document.createElement("p"); hint.className = "note gen-hint"; n.pick.appendChild(hint);
  var cuts = document.createElement("details"); cuts.className = "cuts";
  cuts.innerHTML = '<summary>Cut scenes out (optional)</summary>' +
    '<p class="note">Anything else you don’t want in the movie? Type its start and end time, one per line. Those parts are removed completely, picture and sound.</p>' +
    '<textarea class="cut-times" spellcheck="false" aria-label="Timestamps to cut" placeholder="12:30-13:05&#10;1:02:03-1:02:40"></textarea>' +
    '<button type="button" class="btn quiet cut-file">Upload a text file</button><input type="file" accept=".txt,.csv,text/plain" hidden>' +
    '<p class="note">12:30 means 12 minutes 30 seconds. Use the original movie’s times. Cutting has to save the picture again, so it takes longer.</p>';
  n.pick.appendChild(cuts);
  var cutFile = cuts.querySelector("input"), cutText = cuts.querySelector("textarea");
  cuts.querySelector(".cut-file").addEventListener("click", function(){ cutFile.click(); });
  cutFile.addEventListener("change", function(){
    var f = cutFile.files[0]; if(!f) return;
    if(f.size > 200000){ toast("That file is too big to be a list of timestamps.", true); cutFile.value = ""; return; }
    f.text().then(function(t){ cutText.value = (cutText.value.trim() ? cutText.value.trim() + "\n" : "") + t.trim(); });
    cutFile.value = "";
  });
  var sel = n.pick.querySelector(".pick-sub");
  function showHint(){
    var v = sel.value, t = "";
    var gen = "Making subtitles runs on your Mac and can take a while for a full movie. It listens twice, with two speech models, to catch hard-to-hear words. Allow about 8 minutes per hour of movie, more on an older Mac. The first time, it downloads the models (about 1.1 GB)." +
        (WHISPER_OK ? "" : " It needs whisper.cpp first: open Terminal and run brew install whisper-cpp.");
    if(v === "-2"){
      t = (j.sub_note ? j.sub_note + " " : "") + "Clean Cut will use " + j.fallback + ".";
      if(j.fallback.indexOf("audio") !== -1) t += " " + gen;
    }else if(Number(v) >= 0 && /pictures, read as text/.test(sel.options[sel.selectedIndex].textContent)){
      t = "These subtitles are pictures. Clean Cut reads the words in each one with your Mac's built-in text recognition, which takes a minute or two.";
    }else if(Number(v) <= -10){
      t = "Clean Cut checks the file against the movie's sound and lines it up if the timing is off.";
    }else if(v === "-1"){
      t = (j.sub_default === -1 && j.sub_note ? j.sub_note + " " : "") +
          "Clean Cut will listen to the movie and write its own subtitles. " + gen;
    }
    hint.hidden = !t; hint.textContent = t;
  }
  var lastSub = sel.value;
  sel.addEventListener("change", function(){
    if(sel.value !== "-3"){ lastSub = sel.value; showHint(); return; }
    hint.hidden = false; hint.textContent = "Pick the subtitle file in the window that opened.";
    api("/api/subfile", {id:j.id}).then(function(r){
      if(r.ok && r.option){
        var op = sel.querySelector('option[value="' + r.option.i + '"]');
        if(!op){
          op = document.createElement("option"); op.value = r.option.i; op.textContent = r.option.label;
          sel.insertBefore(op, sel.querySelector('option[value="-3"]'));
        }
        sel.value = String(r.option.i);
      }else sel.value = lastSub;
      lastSub = sel.value; showHint();
    }).catch(function(){ sel.value = lastSub; showHint(); });
  });
  showHint();
}

function drawMarks(n, j){
  var key = (j.mutes || []).length + ":" + j.duration;
  if(key === n.lastMarks) return;
  n.lastMarks = key;
  n.marks.innerHTML = "";
  if(!j.duration) return;
  (j.mutes || []).forEach(function(m){
    var i = document.createElement("i");
    i.style.left = (100 * m[0] / j.duration) + "%";
    i.style.width = (100 * (m[1] - m[0]) / j.duration) + "%";
    i.title = clock(m[0]);
    n.marks.appendChild(i);
  });
}

function buildReview(n, j){
  var items = j.religious || [], total = 0, counts = {}, askWord = {}, kept = 0;
  function left(r, p){ return p[1] && r.keep.indexOf(p[0].toLowerCase()) >= 0; }
  items.forEach(function(r){ r.parts.forEach(function(p){ if(p[1]){ total++; var k = p[0].toLowerCase(); counts[k] = (counts[k] || 0) + 1; if(p[1] === "ask") askWord[k] = true; if(left(r, p)) kept++; } }); });
  n.review.innerHTML =
    '<div class="rv-head"><b>Clean Cut caught ' + plural(total, "word", "words") + ' in ' + plural(items.length, "line", "lines") + '</b>' +
    '<span class="bulk"><button class="link" data-all="mute">Mute all</button><button class="link" data-all="keep">Keep all</button></span></div>' +
    '<p class="rv-note"></p>' +
    '<div class="rv-chips"></div><ul class="rv-list"></ul>';
  n.review.querySelector(".rv-note").textContent = (kept ?
    plural(kept, "word is", "words are") + " left in, shown in blue at the top. Click one to make it red, and it gets muted. " : "Nothing needs your attention. ") +
    "Everything in red is muted. The top row switches a word everywhere.";
  var list = n.review.querySelector(".rv-list"), chips = n.review.querySelector(".rv-chips");
  Object.keys(counts).sort(function(a, b){ return (askWord[b] ? 1 : 0) - (askWord[a] ? 1 : 0) || counts[b] - counts[a] || (a < b ? -1 : 1); }).forEach(function(k){
    var c = document.createElement("button"); c.type = "button"; c.className = "rv-chip"; c.dataset.word = k;
    c.innerHTML = '<span></span><small></small>'; c.firstChild.textContent = askWord[k] ? k : starWord(k); c.lastChild.textContent = "×" + counts[k];
    c.addEventListener("click", function(){
      var ws = list.querySelectorAll('.rv-word[data-word="' + CSS.escape(k) + '"]'), anyMuted = false;
      [].forEach.call(ws, function(w){ if(w.dataset.keep !== "true") anyMuted = true; });
      [].forEach.call(ws, function(w){ setWord(w, anyMuted); });
      paintReview(n);
    });
    chips.appendChild(c);
  });
  function blue(r){ return r.parts.some(function(p){ return left(r, p); }); }
  var groups = [["Left in, your call", items.filter(blue)], ["Muted", items.filter(function(r){ return !blue(r); })]];
  function group(text){ var li = document.createElement("li"); li.className = "rv-group"; li.style.display = "block"; li.textContent = text; list.appendChild(li); }
  groups.forEach(function(g){
   if(g[1].length) group(g[0] + ": " + plural(g[1].length, "line", "lines"));
   g[1].forEach(function(r){
    var li = document.createElement("li");
    var t = document.createElement("time"); t.textContent = clock(r.start);
    var mid = document.createElement("div"), line = document.createElement("span"); line.className = "rv-line";
    r.parts.forEach(function(p){
      if(!p[1]){ line.appendChild(document.createTextNode(p[0])); return; }
      var w = document.createElement("button"); w.type = "button"; w.className = "rv-word " + p[1];
      w.dataset.word = p[0].toLowerCase(); w.dataset.text = p[0]; w.textContent = p[0];
      w.addEventListener("click", function(){ setWord(w, w.dataset.keep !== "true"); paintReview(n); });
      setWord(w, left(r, p));
      line.appendChild(w);
    });
    var sm = document.createElement("small"); sm.className = "rv-why";
    mid.appendChild(line); mid.appendChild(sm);
    li.dataset.i = r.i;
    li.appendChild(t); li.appendChild(mid); list.appendChild(li);
   });
  });
  [].forEach.call(n.review.querySelectorAll("[data-all]"), function(b){
    b.addEventListener("click", function(){
      [].forEach.call(list.querySelectorAll(".rv-word"), function(w){ setWord(w, b.dataset.all === "keep"); });
      paintReview(n);
    });
  });
  n.reviewWholeLine = j.whole_line;
  paintReview(n);
}
// Muted swear words are shown starred out (b******t); kept ones and the ones to check (hell, God ...) in full.
function starWord(t){
  if(t.length <= 3) return t.charAt(0) + "**".slice(0, Math.max(1, t.length - 1));
  return t.charAt(0) + new Array(t.length - 1).join("*") + t.charAt(t.length - 1);
}
function setWord(w, keep){
  w.dataset.keep = keep ? "true" : "false";
  if(w.dataset.text) w.textContent = (keep || w.classList.contains("ask")) ? w.dataset.text : starWord(w.dataset.text);
  w.setAttribute("aria-pressed", keep ? "true" : "false");
  w.title = keep ? "Kept: click to mute" : "Muted: click to keep";
}
function paintReview(n){
  [].forEach.call(n.review.querySelectorAll(".rv-list li[data-i]"), function(li){
    var ws = li.querySelectorAll(".rv-word"), kept = 0;
    [].forEach.call(ws, function(w){ if(w.dataset.keep === "true") kept++; });
    li.classList.toggle("kept", kept === ws.length);
    var why = li.querySelector(".rv-why");
    why.textContent = (kept && kept < ws.length && n.reviewWholeLine) ? "This line still goes silent for the other word. The kept word won’t be starred out." : "";
  });
  [].forEach.call(n.review.querySelectorAll(".rv-chip"), function(c){
    var ws = n.review.querySelectorAll('.rv-word[data-word="' + CSS.escape(c.dataset.word) + '"]'), kept = 0;
    [].forEach.call(ws, function(w){ if(w.dataset.keep === "true") kept++; });
    c.dataset.state = kept === 0 ? "mute" : kept === ws.length ? "keep" : "some";
  });
}
function reviewChoice(card){
  var out = [];
  [].forEach.call(card.querySelectorAll(".review .rv-list li[data-i]"), function(li){
    var words = [];
    [].forEach.call(li.querySelectorAll('.rv-word[data-keep="true"]'), function(w){ if(words.indexOf(w.dataset.word) < 0) words.push(w.dataset.word); });
    if(words.length) out.push([Number(li.dataset.i), words]);
  });
  return out;
}

function drawLines(n, j){
  var lines = j.lines || [];
  var key = lines.length + ":" + (j.kept || []).join(",");
  if(key === n.lastLines) return;
  n.lastLines = key;
  n.linesSum.textContent = "See the " + plural(lines.length, "muted line", "muted lines");
  n.lines.innerHTML = "";
  lines.forEach(function(l){
    var li = document.createElement("li"), t = document.createElement("time"), s = document.createElement("span");
    t.textContent = clock(l[0]);
    String(l[1]).split("****").forEach(function(part, k){
      if(k){ var m = document.createElement("mark"); m.textContent = "****"; s.appendChild(m); }
      s.appendChild(document.createTextNode(part));
    });
    li.appendChild(t); li.appendChild(s); n.lines.appendChild(li);
  });
}

function update(n, j){
  var st = j.status, working = (st === "scanning" || st === "encoding");
  n.title.textContent = j.name; n.title.title = j.path;
  n.root.setAttribute("data-status", st);

  if(st === "choose"){ if(!n.pickBuilt){ buildPicker(n, j); n.pickBuilt = true; } n.pick.hidden = false; }
  else n.pick.hidden = true;
  if(st === "review"){ if(!n.reviewBuilt){ buildReview(n, j); n.reviewBuilt = true; } n.review.hidden = false; }
  else n.review.hidden = true;

  var label = STATE[st] || st;
  if(st === "encoding") label = Math.floor(j.percent) + "%" + (j.eta != null ? ", " + eta(j.eta) : "");
  if(st === "scanning" && j.gen_percent != null) label = "Making subtitles, " + Math.floor(j.gen_percent) + "%";
  if(st === "done" && j.preview) label = "Preview";
  if(st === "done" && j.nothing) label = "Already clean";
  n.state.textContent = label;

  var note = "";
  if(st === "probing") note = "Reading the movie’s audio and subtitle tracks.";
  else if(st === "choose") note = "Clean Cut reads the subtitles to find swear words, then mutes them in the audio.";
  else if(st === "queued") note = "Starts when the movie ahead of it finishes.";
  else if(st === "review") note = (j.sub_note ? j.sub_note + " " : "") + "Scan finished. Check the blue words, then save.";
  else if(st === "scanning") note = j.stage || "Reading the subtitles.";
  else if(st === "failed"){
    var parts = (j.detail || "").split("\n\n"), first = parts[0] || "";
    var plainFirst = first && first.indexOf("\n") === -1 && first.length < 400;
    note = j.error + (plainFirst ? " " + first : "");
  }
  else if(st === "cancelled") note = "Stopped. No half-finished file was left behind.";
  else if(st === "done" && j.nothing) note = (j.religious || []).length ? "Every word Clean Cut caught was left in, so no new file was needed." : "Checked " + j.cues.toLocaleString() + " subtitle lines and found no swear words, so no new file was made.";
  else if(st === "done" && j.preview) note = "Preview only. No file was made.";
  n.note.textContent = note; n.note.hidden = !note;
  n.note.className = "note" + (st === "failed" ? " bad" : "");

  var showReel = working || (st === "done" && !j.nothing);
  n.reel.hidden = !showReel; n.scale.hidden = !showReel;
  if(showReel){
    var making = st === "scanning" && j.gen_percent != null;
    var scanningNow = st === "scanning" && !making && !(j.mutes || []).length;
    n.reel.classList.toggle("scanning", scanningNow);
    var pct = st === "done" ? 100 : st === "encoding" ? Math.max(0, Math.min(100, (j.percent - 5) / 94 * 100)) : making ? j.gen_percent : 0;
    n.fill.style.width = scanningNow ? "" : pct + "%";
    n.playhead.hidden = !(st === "encoding" || making);
    n.playhead.style.left = pct + "%";
    drawMarks(n, j);
    var count = (j.lines || []).length;
    n.s1.textContent = count ? plural(count, "line", "lines") + " muted, " + secs(j.silenced) + " of silence" : (making ? "Writing subtitles" : st === "scanning" ? "Looking for swear words" : "");
    n.s2.textContent = j.duration ? clock(j.duration) : "";
  }

  var done = st === "done" && !j.nothing && !j.preview;
  n.doneNote.hidden = !done;
  if(done) n.doneNote.textContent = "Saved " + (j.out_folder ? "in the folder \u201c" + j.out_folder + "\u201d" : "next to the original") + " as " + j.out_name + ", with two subtitle tracks: Full Movie, and Mute Context (only the muted lines)." +
    ((j.cuts || []).length ? " " + plural(j.cuts.length, "scene", "scenes") + " cut, " + secs(j.cuts.reduce(function(t, c){ return t + c[1] - c[0]; }, 0)) + " removed." : "");

  var hasLines = (j.lines || []).length > 0 && (st === "done" || working);
  n.linesBox.hidden = !hasLines;
  if(hasLines) drawLines(n, j);

  var techText = "";
  if(st === "failed" && j.detail){
    var ps = j.detail.split("\n\n");
    techText = (ps[0].indexOf("\n") === -1 && ps[0].length < 400) ? ps.slice(1).join("\n\n") : j.detail;
  }
  n.tech.hidden = !techText; n.techPre.textContent = techText;

  if(n.lastStatus !== st){ n.lastStatus = st; setActions(n, j); }
}

/* ---- settings ---- */
var SET = null, SETDEF = null, saveTimer = null, setBuilt = false;
function segRow(label, note, example, kind, id, choices){
  var row = document.createElement("div"); row.className = "row";
  var left = document.createElement("div");
  var b = document.createElement("b"); b.textContent = label; left.appendChild(b);
  if(note){ var sm = document.createElement("small"); sm.textContent = note; left.appendChild(sm); }
  if(example){ var q = document.createElement("q"); q.textContent = example; left.appendChild(q); }
  var seg = document.createElement("div"); seg.className = "seg"; seg.setAttribute("role", "group"); seg.setAttribute("aria-label", label);
  choices.forEach(function(c){
    var btn = document.createElement("button"); btn.type = "button"; btn.textContent = c[1]; btn.dataset.v = c[0];
    if(c[0] === "mute") btn.className = "mute";
    btn.addEventListener("click", function(){ SET[kind][id] = c[0]; paintSeg(seg, c[0]); queueSave(); });
    seg.appendChild(btn);
  });
  seg.dataset.kind = kind; seg.dataset.id = id;
  row.appendChild(left); row.appendChild(seg);
  return row;
}
function paintSeg(seg, v){ [].forEach.call(seg.children, function(b){ b.setAttribute("aria-pressed", b.dataset.v === v ? "true" : "false"); }); }
function paintAll(){
  [].forEach.call(document.querySelectorAll(".seg[data-kind]"), function(seg){ paintSeg(seg, SET[seg.dataset.kind][seg.dataset.id]); });
  var allowed = Object.keys(SET.words).filter(function(k){ return SET.words[k] === "allow"; }).length;
  $("#wordsNote").textContent = "Every swear word is muted" + (allowed ? ", except " + allowed + (allowed === 1 ? " group" : " groups") + " you allowed" : "") +
    ". Hell, God, Jesus, Christ, d**k and c**k are left in for you to check after each scan, except in \u201cwhat the hell\u201d (or who, where, when, why, how), \u201cmy God\u201d, \u201coh God\u201d and \u201ca d**k\u201d, which are always muted.";
  $("#extraWords").value = SET.extra_words.join(", ");
  paintSeg($("#segLine"), SET.whole_line ? "line" : "word");
  paintSeg($("#segFormat"), SET.format);
  var own = SET.save_to === "folder";
  paintSeg($("#segSave"), SET.save_to);
  $("#saveNote").textContent = own ? "Every clean copy goes in the folder you picked." : "The clean copy goes back where the movie came from.";
  $("#folderRow").hidden = !own; $("#folderPath").textContent = SET.save_folder;
  $("#linePad").value = SET.line_pad; $("#padOut").textContent = Number(SET.line_pad).toFixed(2) + " s";
  $("#padRow").hidden = !SET.whole_line;
}
function queueSave(){
  clearTimeout(saveTimer);
  saveTimer = setTimeout(function(){
    api("/api/settings", {settings: SET}).then(function(r){ SET = r.settings; toast("Saved"); })
      .catch(function(){ toast("Couldn't save settings.", true); });
  }, 350);
}
function buildSettings(data){
  SET = data.settings; SETDEF = data.defaults;
  var w = $("#wordRows"); w.innerHTML = "";
  data.words.forEach(function(x){ w.appendChild(segRow(x.word, x.note, "", "words", x.id, [["mute","Mute"],["allow","Allow"]])); });
  setBuilt = true; paintAll();
}
function showWords(open){ $("#wordList").hidden = !open; $("#toggleWords").textContent = open ? "Hide the word list" : "Show the word list"; }
$("#toggleWords").addEventListener("click", function(){ showWords($("#wordList").hidden); });
function openSettings(){
  showWords(false);
  document.body.classList.add("in-settings"); $("#settingsView").hidden = false; window.scrollTo(0, 0);
  api("/api/settings", {}).then(buildSettings).catch(function(){ toast("Couldn't load settings.", true); });
}
function closeSettings(){ document.body.classList.remove("in-settings"); $("#settingsView").hidden = true; window.scrollTo(0, 0); }
$("#openSettings").addEventListener("click", openSettings);
$("#closeSettings").addEventListener("click", closeSettings);
document.addEventListener("keydown", function(e){ if(e.key === "Escape" && !$("#settingsView").hidden) closeSettings(); });
[].forEach.call(document.querySelectorAll("[data-bulk]"), function(b){
  b.addEventListener("click", function(){
    var p = b.dataset.bulk.split(":"); Object.keys(SET[p[0]]).forEach(function(k){ SET[p[0]][k] = p[1]; });
    paintAll(); queueSave();
  });
});
$("#extraWords").addEventListener("input", function(){ SET.extra_words = this.value.split(","); queueSave(); });
$("#extraWords").addEventListener("change", function(){ setTimeout(function(){ $("#extraWords").value = SET.extra_words.join(", "); }, 500); });
[].forEach.call($("#segLine").children, function(b){ b.addEventListener("click", function(){ SET.whole_line = b.dataset.v === "line"; paintAll(); queueSave(); }); });
[].forEach.call($("#segFormat").children, function(b){ b.addEventListener("click", function(){ SET.format = b.dataset.v; paintAll(); queueSave(); }); });
function pickFolder(){
  var all = [].slice.call($("#segSave").children).concat($("#pickFolder"));
  all.forEach(function(b){ b.disabled = true; });
  api("/api/folder", {}).then(function(r){
    if(r.error) toast(r.error, true);
    if(r.folder){ SET.save_folder = r.folder; SET.save_to = "folder"; paintAll(); queueSave(); }
  }).catch(function(){ toast("Couldn't open the folder picker.", true); })
    .then(function(){ all.forEach(function(b){ b.disabled = false; }); });
}
$("#pickFolder").addEventListener("click", pickFolder);
[].forEach.call($("#segSave").children, function(b){ b.addEventListener("click", function(){
  if(b.dataset.v === "folder" && !SET.save_folder) return pickFolder();
  SET.save_to = b.dataset.v; paintAll(); queueSave();
}); });
$("#linePad").addEventListener("input", function(){ SET.line_pad = Number(this.value); $("#padOut").textContent = SET.line_pad.toFixed(2) + " s"; queueSave(); });
$("#resetSettings").addEventListener("click", function(){ SET = JSON.parse(JSON.stringify(SETDEF)); paintAll(); queueSave(); });

function render(state){
  $("#ffbanner").hidden = state.ffmpeg_ok;
  WHISPER_OK = state.whisper_ok !== false;
  var jobsEl = $("#jobs"), ids = {};
  state.jobs.forEach(function(j){
    ids[j.id] = true;
    var n = nodes[j.id];
    if(!n){ n = nodes[j.id] = create(j); jobsEl.insertBefore(n.root, jobsEl.firstChild); }
    update(n, j);
  });
  Object.keys(nodes).forEach(function(id){ if(!ids[id]){ nodes[id].root.remove(); delete nodes[id]; } });
  var has = state.jobs.length > 0;
  document.body.classList.toggle("has-jobs", has);
  $("#dropTitle").textContent = has ? "Drop another movie" : "Drop a movie here";
  $("#listHead").hidden = !has;
  $("#clear").hidden = !state.jobs.some(function(j){ return ["probing","choose","queued","scanning","encoding"].indexOf(j.status) === -1; });
}

$("#jobs").addEventListener("click", function(e){
  var b = e.target.closest("button[data-act]"); if(!b) return;
  var card = b.closest(".job"), id = card.getAttribute("data-id"), act = b.getAttribute("data-act");
  if(act === "start"){
    var a = card.querySelector(".pick-audio"), s = card.querySelector(".pick-sub");
    if(!a || !s) return;
    b.disabled = true;
    api("/api/start", {id:id, audio:Number(a.value), sub:Number(s.value), cuts:card.querySelector(".cut-times").value}).then(function(r){
      if(!r.ok){ b.disabled = false; toast(r.error || "Couldn’t start. Try again.", true); }
    }).catch(function(){ b.disabled = false; toast("Couldn’t reach Clean Cut. Try again.", true); });
    return;
  }
  if(act === "review"){
    var keep = reviewChoice(card);
    b.disabled = true;
    api("/api/review", {id:id, keep:keep}).then(function(r){
      if(!r.ok){ b.disabled = false; toast(r.error || "Couldn’t continue. Try again.", true); }
    }).catch(function(){ b.disabled = false; toast("Couldn’t reach Clean Cut. Try again.", true); });
    return;
  }
  if(act === "cancel"){ b.disabled = true; b.textContent = "Stopping…"; }
  api("/api/" + act, {id:id}).catch(function(){ b.disabled = false; toast("Couldn’t reach Clean Cut. Try again.", true); });
});
$("#clear").addEventListener("click", function(){ api("/api/clear", {}); });

$("#choose").addEventListener("click", function(){
  var b = $("#choose"); b.disabled = true; b.textContent = "Choosing…";
  api("/api/choose", {opts:opts}).catch(function(){}).then(function(){ b.disabled = false; b.textContent = "Choose a movie"; });
});
var depth = 0;
window.addEventListener("dragenter", function(e){ e.preventDefault(); depth++; document.body.classList.add("dragging"); });
window.addEventListener("dragleave", function(){ depth--; if(depth <= 0){ depth = 0; document.body.classList.remove("dragging"); } });
window.addEventListener("dragover", function(e){ e.preventDefault(); });
window.addEventListener("drop", function(e){
  e.preventDefault(); depth = 0; document.body.classList.remove("dragging");
  var files = [].slice.call(e.dataTransfer.files || []).map(function(f){ return {name:f.name, size:f.size}; });
  if(!files.length) return;
  toast("Finding " + (files.length > 1 ? "your movies" : files[0].name) + "…");
  api("/api/resolve", {files:files, opts:opts}).then(function(r){
    if(r.missing && r.missing.length) toast("Couldn’t find “" + r.missing[0] + "”. Use Choose a movie instead.", true);
    else $("#toast").className = "toast";
  }).catch(function(){ toast("Couldn’t add that movie. Use Choose a movie instead.", true); });
});

var fails = 0;
function tick(){
  api("/api/state").then(function(s){ fails = 0; $("#offline").hidden = true; render(s); })
    .catch(function(){ if(++fails > 3) $("#offline").hidden = false; })
    .then(function(){ setTimeout(tick, 700); });
}
tick();
window.addEventListener("pagehide", function(){ try{ navigator.sendBeacon("/api/bye?t=" + TOKEN, "{}"); }catch(e){} });
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
