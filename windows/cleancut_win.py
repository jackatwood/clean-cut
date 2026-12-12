"""Clean Cut for Windows: the one program the installer puts on the PC.

  CleanCut.exe [movies...]   opens Clean Cut in the browser (and adds the movies)
  CleanCut.exe --engine ...  the cleaning engine (started by Clean Cut itself)
  CleanCut.exe --ocr         the picture-subtitle reader (started by the engine)
"""
import os
import subprocess
import sys

# A program without a console window must not flash one up for ffmpeg and friends.
if os.name == "nt":
    _popen_init = subprocess.Popen.__init__

    def _quiet_init(self, *args, **kwargs):
        if not kwargs.get("creationflags"):
            kwargs["creationflags"] = 0x08000000   # CREATE_NO_WINDOW
        _popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _quiet_init

# With no console, Python has nowhere to print; give it somewhere harmless.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))
    else:
        try:
            getattr(sys, _name).reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "--engine":
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        import mute_profanity_v3_fixed as engine
        return engine.main() or 0
    if mode == "--ocr":
        import cleancut_ocr_win
        return cleancut_ocr_win.main()
    import movie_muter_ui
    return movie_muter_ui.main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
