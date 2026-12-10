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

os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")
os.environ["PYTHONUNBUFFERED"] = "1"

HERE = os.path.dirname(os.path.abspath(__file__))
CORE_PATH = os.path.join(HERE, "mute_profanity_v3_fixed.py")
APP_DIR = os.environ.get("MOVIE_MUTER_HOME") or os.path.expanduser(
    "~/Library/Application Support/CleanCut")
STATE_FILE = os.path.join(APP_DIR, "server.json")
LEAD_PAD = 0.60  # subtitle timing only says roughly when a word is spoken,
TAIL_PAD = 0.50  # so mute a little early and a little late
VERSION = "5.1"

DEFAULT_OPTS = {"preview": False}
ACTIVE = ("probing", "queued", "scanning", "encoding")   # working right now
BUSY = ACTIVE + ("choose",)                              # working, or waiting for the person's track choice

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
    if _core[0] is None:
        spec = importlib.util.spec_from_file_location("mute_core", CORE_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _core[0] = mod
    return _core[0]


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
        self.srt_path = None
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
            "error": self.error,
            "detail": self.detail,
            "preview": self.preview,
            "nothing": self.nothing,
            "track": self.track_desc,
            "sub_note": self.sub_note,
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
                    "Open Terminal and run:  brew install ffmpeg")
    if not os.path.isfile(CORE_PATH):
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
        if not audio:
            return fail(job, "This file has no audio track, so there's nothing to mute.")
        job.audio_options = [{"i": t["index"], "label": t["label"]} for t in audio]
        job.sub_options = [{"i": t["index"], "label": t["label"], "usable": t["usable"]}
                           for t in subs]
        # Always offer to make subtitles from the audio. It's the only choice when the movie
        # has no subtitles, or only picture subtitles that can't be read as text.
        job.sub_options.append({"i": -1, "label": "Make subtitles from the audio", "usable": True})
        job.audio_default = c.suggest_audio(audio)
        default_sub = c.suggest_subtitle(subs)
        job.sub_default = -1 if default_sub is None else default_sub
        if not subs:
            job.sub_note = "This movie has no subtitles built in, so Clean Cut will make them from the audio."
        elif default_sub is None:
            job.sub_note = ("This movie's subtitles are pictures, which can't be read as text, "
                            "so Clean Cut will make subtitles from the audio.")
    except Exception as exc:
        return fail(job, "Something unexpected happened.", "%s: %s" % (type(exc).__name__, exc))
    with LOCK:
        if job.cancel_requested or job.status == "cancelled":
            return
        job.status = "choose"
        job.stage = "Pick the tracks to use"


def start_job(job, audio, sub):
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
            return "That subtitle track is picture-based and can't be read. Pick another one."
        if sub == -1 and not core().find_whisper():
            return core().WHISPER_MISSING
        job.generate = (sub == -1)

        def plain(label):
            return re.sub(r"^\d+\.\s*", "", label)
        job.audio_track, job.sub_track = audio, sub
        if job.generate:
            job.track_desc = "audio track %d (%s) and subtitles made from the audio" % (
                audio + 1, plain(a[0]["label"]))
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
        if step == "download":
            job.stage = "Downloading the speech model (one time only, about 490 MB): %d%%" % pct
            job.gen_percent = 0.0
        elif step == "audio":
            job.stage = "Reading the audio"
        else:
            job.stage = "Listening to the movie and writing subtitles"
            job.gen_percent = pct

    def keep(proc):
        job.proc = proc
    try:
        c.generate_srt(job.path, job.audio_track, job.srt_path, progress, keep)
    except Exception as exc:
        if job.cancel_requested:
            return
        msg = str(exc)
        if msg == c.WHISPER_MISSING:
            raise UserError("Making subtitles needs whisper.cpp.",
                            "Open Terminal and run:  brew install whisper-cpp")
        raise UserError("Couldn't make subtitles for this movie.", msg)
    finally:
        job.proc = None
        job.gen_percent = None


def scan(job):
    """Read the chosen subtitle track and find every swear word in it."""
    c = core()
    if job.generate:
        make_subtitles(job, c)
        if job.cancel_requested:
            return
    job.stage = "Reading the subtitle track"
    job.percent = 2.0
    with tempfile.TemporaryDirectory() as tmp:
        srt = job.srt_path if job.generate else os.path.join(tmp, "subs.srt")
        try:
            if not job.generate:
                c.extract_srt(job.path, job.sub_track, srt)
            cues = c.parse_srt(srt)
        except subprocess.CalledProcessError as exc:
            raise UserError("I couldn't read that subtitle track.",
                            "Remove this movie, add it again, and try a different subtitle track.\n\n"
                            + (exc.stderr or str(exc)))
        except Exception as exc:
            raise UserError("I couldn't read that subtitle track.",
                            "%s: %s" % (type(exc).__name__, exc))
    if not cues:
        raise UserError("That subtitle track has no readable lines.",
                        "Remove this movie, add it again, and try a different subtitle track.")

    job.stage = "Finding swear words"
    job.percent = 4.0
    pattern = c.build_pattern()
    hits = c.find_hits(cues, pattern, LEAD_PAD, TAIL_PAD)
    job.stage = "Scan complete; preparing export"
    job.percent = 5.0
    job.cues = len(cues)
    # Show the actual word in the interface; never replace it with asterisks.
    job.hits = [[round(start, 2), token] for start, _, token in hits]
    merged = c.merge([(start, end) for start, end, _ in hits])
    job.silenced = sum(end - start for start, end in merged)
    job.mutes = [[round(a, 2), round(b, 2)] for a, b in merged]
    job.lines = [[round(a, 2), c.censor(text, pattern)] for a, b, text in cues
                 if pattern.search(text)]
    try:
        job.duration = c.media_duration(job.path) or (cues[-1][1] if cues else 0.0)
    except Exception:
        job.duration = cues[-1][1] if cues else 0.0


def disk_check(job):
    size = os.path.getsize(job.path)
    need = size * 1.05 + 300 * 1024 * 1024
    free = shutil.disk_usage(os.path.dirname(job.path)).free
    if free < need:
        raise UserError(
            "Not enough free space to save the clean copy.",
            "This movie needs about %s free and this drive has %s. "
            "Free up some room (or move the movie to a bigger drive) and try again."
            % (human_gb(need), human_gb(free)))


def explain_failure(tail_text):
    low = tail_text.lower()
    if "no space left" in low:
        return ("Your drive ran out of space while saving.",
                "Free up room about the size of the movie and try again.")
    if "permission denied" in low or "operation not permitted" in low:
        return ("macOS wouldn't let me save there.",
                "Move the movie to a folder like Movies or Downloads and try again.")
    return ("Something went wrong while saving.", "")


def encode(job):
    c = core()
    try:
        duration = c.media_duration(job.path) or 0.0
    except Exception:
        duration = 0.0
    out = os.path.splitext(job.path)[0] + ".clean.mp4"
    job.out_path = out
    cmd = [sys.executable, CORE_PATH, job.path, "--audio-track", str(job.audio_track),
           "--lead-pad", str(LEAD_PAD), "--tail-pad", str(TAIL_PAD)]
    cmd += ["--srt", job.srt_path] if job.generate else ["--subtitle-track", str(job.sub_track)]
    job.status = "encoding"
    job.stage = "Starting export and preparing subtitle tracks"
    job.percent = 5.0
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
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


def stop_process(proc):
    """Stop the wrapper script AND the ffmpeg it started."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            pass


def run_job(job):
    job.started_at = time.time()
    job.status = "scanning"
    job.stage = "Starting movie inspection"
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return fail(job, "ffmpeg isn't installed yet.",
                    "Open Terminal and run:  brew install ffmpeg")
    if not os.path.isfile(CORE_PATH):
        return fail(job, "mute_profanity_v3_fixed.py is missing from the app.",
                    "Rebuild the app by double-clicking Build Clean Cut.command.")
    try:
        scan(job)
        if job.cancel_requested:
            job.status = "cancelled"
            return
        if not job.hits:
            job.nothing = True
            job.status = "done"
            return
        if job.opts.get("preview"):
            job.preview = True
            job.status = "done"
            return
        disk_check(job)
        encode(job)
    except UserError as e:
        fail(job, e.message, e.detail)
    except Exception as e:
        fail(job, "Something unexpected happened.", "%s: %s" % (type(e).__name__, e))


def worker():
    while True:
        job = None
        with LOCK:
            for j in JOBS:
                if j.status == "queued":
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
        roots = [os.path.join(home, d) for d in ("Downloads", "Movies", "Desktop", "Documents")]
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


def choose_files():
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
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN), "text/html")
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
                "whisper_ok": bool(core().find_whisper()) if os.path.isfile(CORE_PATH) else False,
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
        if path == "/api/start":
            err = start_job(find_job(body.get("id")), body.get("audio"), body.get("sub"))
            return self._json({"ok": not err, "error": err})
        if path == "/api/cancel":
            job = find_job(body.get("id"))
            if job:
                job.cancel_requested = True
                if job.status in ("probing", "queued", "choose"):
                    job.status = "cancelled"
                elif job.proc is not None:
                    stop_process(job.proc)
            return self._json({"ok": True})
        if path in ("/api/reveal", "/api/play"):
            job = find_job(body.get("id"))
            if job:
                target = job.out_path if job.out_path and os.path.exists(job.out_path) else job.path
                cmd = ["open", "-R", target] if path == "/api/reveal" else ["open", target]
                try:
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
        with open(STATE_FILE) as f:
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
    with open(STATE_FILE, "w") as f:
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
  --ink:#EEF2FB; --dim:#93A0C2; --cut:#3D8BFF; --caption:#FFD23F; --bad:#FF7A85;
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

.banner{border-radius:10px;padding:12px 16px;margin-bottom:16px;background:var(--screen);box-shadow:inset 3px 0 0 var(--caption)}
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

/* the timeline: the whole movie, with yellow marks where it goes quiet */
.reel{position:relative;height:34px;margin:18px 0 8px;border-radius:6px;background:var(--screen);overflow:hidden}
.reel .fill{position:absolute;inset:0 auto 0 0;background:var(--screen-hi);transition:width .6s linear}
.reel .playhead{position:absolute;top:0;bottom:0;width:2px;margin-left:-1px;background:var(--cut);box-shadow:0 0 10px var(--cut);transition:left .6s linear}
.reel i{position:absolute;top:7px;bottom:7px;min-width:3px;border-radius:2px;background:var(--caption)}
.reel.scanning .fill{width:30%;animation:scan 1.4s ease-in-out infinite alternate}
@keyframes scan{from{transform:translateX(-100%)}to{transform:translateX(330%)}}
.scale{display:flex;justify-content:space-between;gap:12px;color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums}

.lines-box summary{cursor:pointer;color:var(--dim);margin-top:14px;font-size:14px}
.lines-box summary:hover{color:var(--ink)}
.lines{list-style:none;margin:12px 0 0;padding:0;display:grid;gap:2px;max-height:340px;overflow:auto}
.lines li{display:grid;grid-template-columns:64px 1fr;gap:12px;padding:8px 12px;border-radius:8px;background:var(--screen)}
.lines time{color:var(--dim);font-size:13px;font-variant-numeric:tabular-nums;padding-top:2px}
.lines span{font-weight:600}
.lines mark{background:none;color:var(--caption);letter-spacing:.08em}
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

.toast{position:fixed;left:50%;bottom:24px;translate:-50% 20px;opacity:0;pointer-events:none;background:var(--ink);color:var(--night);
  padding:10px 18px;border-radius:999px;font-weight:600;transition:opacity .2s, translate .2s;max-width:90vw}
.toast.show{opacity:1;translate:-50% 0}
.toast.bad{background:var(--bad);color:#1a0508}

@media (max-width:560px){ .pick{grid-template-columns:1fr} .screen{aspect-ratio:4/3} }
@media (prefers-reduced-motion:reduce){ *{transition:none !important;animation:none !important} }
</style>
</head>
<body>
<main>
  <header class="top">
    <img alt="" src="data:image/png;base64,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">
    <div><h1 class="word">Clean <b>Cut</b></h1><p>Mutes the swearing. Keeps the movie.</p></div>
  </header>

  <div class="banner" id="ffbanner" hidden><b>ffmpeg isn&rsquo;t installed.</b> Open Terminal and run <code>brew install ffmpeg</code>, then try again.</div>
  <div class="banner" id="offline" hidden><b>Clean Cut has closed.</b> Open the Clean Cut app again to keep going.</div>

  <section class="screen" id="drop" aria-label="Drop a movie here">
    <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v14M17 5v14M3 9h4M3 15h4M17 9h4M17 15h4"/></svg>
    <p class="sub" id="dropTitle">Drop a movie here</p>
    <p class="sub-2">MP4 or MKV. No subtitles? Clean Cut can make them. Your original file is never changed.</p>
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
var STATE = {probing:"Reading tracks", choose:"Pick tracks", queued:"Waiting", scanning:"Reading subtitles",
  encoding:"Cleaning", done:"Done", failed:"Couldn’t clean", cancelled:"Stopped"};

function create(j){
  var root = document.createElement("article");
  root.className = "job"; root.setAttribute("data-id", j.id);
  root.innerHTML =
    '<div class="job-top"><h3 class="title"></h3><span class="state"></span></div>' +
    '<p class="note"></p>' +
    '<div class="pick" hidden></div>' +
    '<div class="reel" hidden><div class="fill"></div><div class="marks"></div><div class="playhead" hidden></div></div>' +
    '<div class="scale" hidden><span class="s0">0:00</span><span class="s1"></span><span class="s2"></span></div>' +
    '<p class="note done-note" hidden></p>' +
    '<details class="lines-box" hidden><summary></summary><ul class="lines"></ul></details>' +
    '<details class="tech" hidden><summary>Technical details</summary><pre></pre></details>' +
    '<div class="acts"></div>';
  var q = function(s){ return root.querySelector(s); };
  return {root:root, title:q(".title"), state:q(".state"), note:q(".note"), pick:q(".pick"),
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
  var sel = n.pick.querySelector(".pick-sub");
  function showHint(){
    var gen = sel.value === "-1";
    hint.hidden = !gen && !j.sub_note;
    if(gen){
      hint.textContent = (j.sub_note ? j.sub_note + " " : "Clean Cut will listen to the movie and write its own subtitles. ") +
        "This runs on your Mac and can take a while for a full movie. The first time, it downloads a speech model (about 490 MB)." +
        (WHISPER_OK ? "" : " It needs whisper.cpp first: open Terminal and run brew install whisper-cpp.");
    }else hint.textContent = j.sub_note || "";
  }
  sel.addEventListener("change", showHint); showHint();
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

function drawLines(n, j){
  var lines = j.lines || [];
  if(lines.length === n.lastLines) return;
  n.lastLines = lines.length;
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
  else if(st === "scanning") note = j.stage || "Reading the subtitles.";
  else if(st === "failed"){
    var parts = (j.detail || "").split("\n\n"), first = parts[0] || "";
    var plainFirst = first && first.indexOf("\n") === -1 && first.length < 400;
    note = j.error + (plainFirst ? " " + first : "");
  }
  else if(st === "cancelled") note = "Stopped. No half-finished file was left behind.";
  else if(st === "done" && j.nothing) note = "Checked " + j.cues.toLocaleString() + " subtitle lines and found no swear words, so no new file was made.";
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
  if(done) n.doneNote.textContent = "Saved next to the original as " + j.out_name + ", with two subtitle tracks: the full movie, and only the muted lines.";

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
    api("/api/start", {id:id, audio:Number(a.value), sub:Number(s.value)}).then(function(r){
      if(!r.ok){ b.disabled = false; toast(r.error || "Couldn’t start. Try again.", true); }
    }).catch(function(){ b.disabled = false; toast("Couldn’t reach Clean Cut. Try again.", true); });
    return;
  }
  api("/api/" + act, {id:id});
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
