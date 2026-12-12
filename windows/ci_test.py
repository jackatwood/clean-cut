"""End-to-end test of Clean Cut, run on GitHub's Windows computers.

Starts Clean Cut (the built CleanCut.exe, or the Python source), cleans one movie through the
same steps the page uses (add, scan, review, save), and checks the saved movie.

  python windows/ci_test.py --exe dist/CleanCut/CleanCut.exe windows/tests/Farm Day PGS.mkv
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", help="CleanCut.exe to test (default: the Python source)")
    ap.add_argument("--min-lines", type=int, default=10)
    ap.add_argument("movie")
    a = ap.parse_args()

    if a.exe:   # check the result with the ffprobe that ships with the app
        os.environ["PATH"] = os.path.join(os.path.dirname(os.path.abspath(a.exe)), "bin") + os.pathsep + os.environ["PATH"]
    work = tempfile.mkdtemp(prefix="cleancut-test-")
    home = os.path.join(work, "home")
    os.makedirs(home)
    movie = os.path.join(work, os.path.basename(a.movie))
    shutil.copyfile(a.movie, movie)
    env = dict(os.environ, MOVIE_MUTER_HOME=home, MOVIE_MUTER_NO_BROWSER="1")
    here = os.path.dirname(os.path.abspath(__file__))
    cmd = [a.exe] if a.exe else [sys.executable, os.path.join(here, "cleancut_win.py")]
    if not a.exe:
        env["PYTHONPATH"] = os.pathsep.join([os.path.dirname(here), here])
    app = subprocess.Popen(cmd, env=env)
    try:
        run_test(home, movie, a.min_lines)
    finally:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(app.pid), "/T", "/F"], capture_output=True)
        else:
            app.kill()


def run_test(home, movie, min_lines):
    state_file = os.path.join(home, "server.json")
    t0 = time.time()
    while not os.path.isfile(state_file):
        if time.time() - t0 > 60:
            raise SystemExit("FAIL: Clean Cut didn't start within a minute")
        time.sleep(0.5)
    time.sleep(0.5)
    st = json.load(open(state_file, encoding="utf-8"))
    print("Clean Cut started in %.1f s" % (time.time() - t0))

    def call(path, body=None):
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (st["port"], path),
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"X-Token": st["token"], "Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=10).read())

    page = urllib.request.urlopen("http://127.0.0.1:%d/" % st["port"], timeout=10).read().decode("utf-8")
    if os.name == "nt":
        assert "Show in Finder" not in page and "Runs on your PC" in page, "page isn't worded for Windows"

    name = os.path.basename(movie)

    def job():
        for j in call("/api/state")["jobs"]:
            if j["name"] == name:
                return j

    def wait(states, timeout):
        t, last = time.time(), None
        while time.time() - t < timeout:
            j = job()
            if j and (j["status"], j.get("stage")) != last:
                last = (j["status"], j.get("stage"))
                print("   %5.1f s  %s  %s" % (time.time() - t, j["status"], j.get("stage") or ""))
            if j and j["status"] in states:
                return j
            if j and j["status"] == "done" and "done" not in states:
                raise SystemExit("FAIL: finished early: %s" % json.dumps(j)[:3000])
            if j and j["status"] == "failed":
                raise SystemExit("FAIL: %s\n%s" % (j.get("error"), j.get("detail")))
            time.sleep(0.5)
        raise SystemExit("FAIL: timed out waiting for %s" % (states,))

    call("/api/add", {"paths": [movie]})
    j = wait(("choose", "review", "queued", "scanning"), 60)
    if j["status"] == "choose":
        r = call("/api/start", {"id": j["id"], "audio": j["audio_default"], "sub": j["sub_default"]})
        assert r.get("ok"), r
    t = time.time()
    j = wait(("review",), 900)
    print("Scan took %.1f s" % (time.time() - t))
    lines = j["religious"]
    for r in lines:
        print("   %6.2f  %s" % (r["start"], "".join("[%s]" % p[0] if p[1] else p[0] for p in r["parts"])))
    if len(lines) < min_lines:
        raise SystemExit("FAIL: only %d caught lines (expected at least %d)" % (len(lines), min_lines))

    keep = []
    for r in lines:
        text = "".join(p[0] for p in r["parts"])
        if "bless you" in text:
            keep.append([r["i"], [p[0].lower() for p in r["parts"] if p[1] == "holy"]])
    print("Keeping:", keep)
    call("/api/review", {"id": j["id"], "keep": keep})
    t = time.time()
    j = wait(("done",), 600)
    took = time.time() - t
    print("Saving took %.1f s" % took)

    out = os.path.splitext(movie)[0] + " (cleaned).mkv"
    assert os.path.isfile(out), "no cleaned movie at " + out
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", out],
                                      capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    kinds = [(s["codec_type"], s["codec_name"], (s.get("tags") or {}).get("title", "")) for s in probe["streams"]]
    print("Saved tracks:", kinds)
    subs = [k for k in kinds if k[0] == "subtitle"]
    assert [k[2] for k in subs] == ["Full Movie", "Mute Context"], "subtitle tracks are wrong: %s" % subs
    assert all(k[1] == "subrip" for k in subs), "subtitles aren't text"
    assert sum(k[0] == "video" for k in kinds) == 1 and sum(k[0] == "audio" for k in kinds) == 1

    full = subprocess.run(["ffmpeg", "-v", "error", "-i", out, "-map", "0:s:0", "-f", "srt", "-"],
                          capture_output=True, text=True, encoding="utf-8", check=True).stdout
    assert "****" in full, "nothing was starred out"
    if keep:
        assert re.search(r"God bless you", full), "a kept word was starred out"
    print("PASS: %s" % name)


if __name__ == "__main__":
    main()
