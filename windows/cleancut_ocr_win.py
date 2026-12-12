"""Clean Cut's picture-subtitle reader for Windows.

Reads the words in PNG pictures with Windows' own text recognition (Windows.Media.Ocr).
Works like the Mac helper: each line on stdin is a PNG path, and each output line is
JSON: {"i": <line number>, "text": "...", "done": <how many are finished>}.
"""
import asyncio
import json
import sys


def _engine():
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine
    engine = None
    try:
        engine = OcrEngine.try_create_from_language(Language("en-US"))
    except Exception:
        engine = None
    if engine is None:
        engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("Windows text recognition isn't available. In Settings, open Time & language, "
                           "Language & region, and add English (United States).")
    return engine


async def _read(engine, path):
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage import FileAccessMode, StorageFile
    f = await StorageFile.get_file_from_path_async(path)
    stream = await f.open_async(FileAccessMode.READ)
    try:
        bitmap = await (await BitmapDecoder.create_async(stream)).get_software_bitmap_async()
        result = await engine.recognize_async(bitmap)
        return "\n".join(line.text for line in result.lines)
    finally:
        stream.close()


async def _run(paths):
    # One picture at a time: Windows' reader gives empty results when asked to read
    # several at once.
    engine = _engine()
    for i, path in enumerate(paths):
        text = ""
        for attempt in range(2):
            try:
                text = await _read(engine, path)
                break
            except Exception as exc:
                sys.stderr.write("picture %d: %s\n" % (i, exc))
        sys.stdout.write(json.dumps({"i": i, "text": text, "done": i + 1}) + "\n")
        sys.stdout.flush()


def main():
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    paths = [ln.strip() for ln in sys.stdin.read().splitlines() if ln.strip()]
    try:
        asyncio.run(_run(paths))
    except RuntimeError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
