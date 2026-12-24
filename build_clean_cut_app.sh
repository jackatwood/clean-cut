#!/bin/bash
# Builds "Clean Cut.app" from the files in this folder.
# Keep this script, movie_muter_ui.py and mute_profanity_v3_fixed.py together.
# Clean Cut only needs Python 3 and ffmpeg: no extra Python packages, no AI models.

set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
UI="$DIR/movie_muter_ui.py"
CORE="$DIR/mute_profanity_v3_fixed.py"
LOGO="$DIR/clean_cut_icon.png"
APP="$DIR/Clean Cut.app"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

say() { printf '%s\n' "$*"; }

# 1. The source files are here and have no typos.
for f in "$UI" "$CORE"; do
  if [ ! -f "$f" ]; then
    say "Can't find $(basename "$f") next to this builder."
    say "Put movie_muter_ui.py, mute_profanity_v3_fixed.py and this builder in the same folder."
    exit 1
  fi
done
if ! command -v osacompile >/dev/null 2>&1; then
  say "This builder only works on a Mac."
  exit 1
fi

# 2. Python 3.
PYTHON_BIN=""
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 \
                 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /usr/bin/python3; do
  if [ -x "$candidate" ] && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
    PYTHON_BIN="$candidate"; break
  fi
done
if [ -z "$PYTHON_BIN" ]; then
  say "Python 3 isn't installed. Install it from https://www.python.org/downloads/macos/"
  say "then run this builder again."
  exit 1
fi
for f in "$UI" "$CORE"; do
  if ! "$PYTHON_BIN" -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$f" 2>/tmp/cleancut_syntax.log; then
    say "There's a mistake in $(basename "$f"):"; cat /tmp/cleancut_syntax.log; exit 1
  fi
done
say "Python: $PYTHON_BIN"

# 3. ffmpeg (does the actual muting).
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  say ""
  say "Clean Cut needs ffmpeg, and it isn't installed."
  if command -v brew >/dev/null 2>&1; then
    printf 'Install it now with Homebrew? This takes a few minutes. (y/n) '
    read -r answer
    if [ "$answer" = "y" ] || [ "$answer" = "Y" ]; then
      brew install ffmpeg
    fi
  fi
  if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    say ""
    say "ffmpeg is still missing. Install Homebrew from https://brew.sh, then run:"
    say "    brew install ffmpeg"
    say "and run this builder again."
    exit 1
  fi
fi
say "ffmpeg: $(command -v ffmpeg)"

# 3b. whisper.cpp (optional): makes subtitles from the audio for movies that have none.
if ! command -v whisper-cli >/dev/null 2>&1; then
  say ""
  say "Optional: whisper.cpp lets Clean Cut make subtitles for movies that have none"
  say "(or only picture subtitles). It runs on your Mac."
  if command -v brew >/dev/null 2>&1; then
    printf 'Install it now with Homebrew? (y/n) '
    read -r answer || answer="n"
    if [ "$answer" = "y" ] || [ "$answer" = "Y" ]; then
      brew install whisper-cpp || say "(whisper.cpp didn't install. You can add it later: brew install whisper-cpp)"
    fi
  else
    say "To add it later, install Homebrew from https://brew.sh and run: brew install whisper-cpp"
  fi
fi
command -v whisper-cli >/dev/null 2>&1 && say "whisper.cpp: $(command -v whisper-cli)"

# 4. Stop an older copy of Clean Cut that may still be running.
for STATE in "$HOME/Library/Application Support/CleanCut/server.json" \
             "$HOME/Library/Application Support/MovieMuter/server.json"; do
  if [ -f "$STATE" ]; then
    OLDPID="$("$PYTHON_BIN" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("pid",""))' "$STATE" 2>/dev/null || true)"
    [ -n "$OLDPID" ] && kill "$OLDPID" 2>/dev/null || true
    rm -f "$STATE"
  fi
done
pkill -f movie_muter_ui.py 2>/dev/null || true

# 5. Build the app.
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cat > "$TMP/CleanCut.applescript" <<'APPLESCRIPT'
-- Clean Cut: drop movies on the icon, or double-click it to open the window.
on run
    my launchUI({})
end run
on open theFiles
    set quotedPaths to {}
    repeat with i from 1 to (count of theFiles)
        set end of quotedPaths to quoted form of (POSIX path of (item i of theFiles))
    end repeat
    my launchUI(quotedPaths)
end open
on launchUI(quotedPaths)
    set py to POSIX path of (path to resource "movie_muter_ui.py")
    set AppleScript's text item delimiters to " "
    set argString to quotedPaths as text
    set AppleScript's text item delimiters to ""
    -- Use whichever Python 3 this Mac has (Homebrew on Apple Silicon or Intel, python.org, or Apple's).
    set findPy to "for p in /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /usr/bin/python3; do [ -x \"$p\" ] && echo \"$p\" && exit 0; done; exit 1"
    try
        set pyExec to do shell script findPy
    on error
        display dialog "Clean Cut needs Python 3. Install it from python.org, then open Clean Cut again." buttons {"OK"} default button 1 with icon stop
        return
    end try
    do shell script "export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH; nohup " & quoted form of pyExec & " " & quoted form of py & " " & argString & " >/tmp/cleancut.log 2>&1 &"
end launchUI
APPLESCRIPT

say "Building Clean Cut.app ..."
rm -rf "$APP"
osacompile -o "$APP" "$TMP/CleanCut.applescript"
RES="$APP/Contents/Resources"
cp "$UI" "$RES/movie_muter_ui.py"
cp "$CORE" "$RES/mute_profanity_v3_fixed.py"
cmp -s "$CORE" "$RES/mute_profanity_v3_fixed.py" && cmp -s "$UI" "$RES/movie_muter_ui.py" \
  || { say "Build check failed: the app's copy of the code doesn't match this folder."; exit 1; }

# The picture-subtitle reader (uses the Mac's built-in text recognition).
OCR_SRC="$DIR/cleancut_ocr.swift"
if [ -f "$OCR_SRC" ]; then
  cp "$OCR_SRC" "$RES/cleancut_ocr.swift"
  if command -v swiftc >/dev/null 2>&1; then
    say "Building the picture-subtitle reader (about a minute) ..."
    if swiftc -O -target arm64-apple-macos11 "$OCR_SRC" -o "$TMP/ocr-arm64" 2>/dev/null \
       && swiftc -O -target x86_64-apple-macos11 "$OCR_SRC" -o "$TMP/ocr-x86_64" 2>/dev/null; then
      lipo -create "$TMP/ocr-arm64" "$TMP/ocr-x86_64" -output "$RES/cleancut-ocr"
    else
      swiftc -O "$OCR_SRC" -o "$RES/cleancut-ocr" || say "Couldn't build the picture-subtitle reader; it will be built the first time it's needed."
    fi
  fi
fi

# The AI line checker (uses Apple Intelligence; needs macOS 26 or newer to run).
JUDGE_SRC="$DIR/cleancut_judge.swift"
cp "$JUDGE_SRC" "$RES/cleancut_judge.swift"
if command -v swiftc >/dev/null 2>&1; then
  say "Building the AI line checker ..."
  swiftc -O -parse-as-library -target arm64-apple-macos13.0 "$JUDGE_SRC" -o "$RES/cleancut-judge" 2>/dev/null \
    || say "Couldn't build the AI line checker; only the built-in rules will be used."
fi

# Optional custom icon: put a square clean_cut_icon.png next to this builder.
(
  if [ -f "$LOGO" ]; then
    SET="$TMP/icon.iconset"; mkdir -p "$SET"
    mk() { sips -z "$1" "$1" "$LOGO" --out "$SET/$2" >/dev/null; }
    mk 16 icon_16x16.png; mk 32 icon_16x16@2x.png
    mk 32 icon_32x32.png; mk 64 icon_32x32@2x.png
    mk 128 icon_128x128.png; mk 256 icon_128x128@2x.png
    mk 256 icon_256x256.png; mk 512 icon_256x256@2x.png
    mk 512 icon_512x512.png; mk 1024 icon_512x512@2x.png
    iconutil -c icns "$SET" -o "$RES/droplet.icns"
    rm -f "$RES/Assets.car"
    /usr/libexec/PlistBuddy -c "Delete :CFBundleIconName" "$APP/Contents/Info.plist" >/dev/null 2>&1 || true
  fi
) || say "(Couldn't set the custom icon. The app still works.)"

codesign --force --deep --sign - "$APP" >/dev/null 2>&1 || true
xattr -cr "$APP" 2>/dev/null || true
touch "$APP"
say ""
say "Built: $APP"
say "Double-click it, or drop a movie on it."
