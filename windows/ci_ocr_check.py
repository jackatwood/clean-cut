"""Shows what the picture-subtitle reader gets from a movie (run on GitHub's Windows computers)."""
import os, sys, tempfile
sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
import mute_profanity_v3_fixed as m
movie = sys.argv[1]
codec = "dvd_subtitle" if "DVD" in movie else "hdmv_pgs_subtitle"
dest = os.path.join(tempfile.mkdtemp(), "out.srt")
print("helper:", m.find_ocr_helper())
n = m.read_picture_subs(movie, 0, codec, dest, progress=lambda t: print("  ", t))
print(n, "lines")
print(open(dest, encoding="utf-8").read()[:1500])
if n < 20:
    raise SystemExit("FAIL: only %d lines read" % n)
