<img src="icon/clean_cut_icon.png" width="128" alt="Clean Cut app icon">

# Clean Cut

An app for Mac and Windows that makes a family-friendly copy of a movie. It reads the movie's English
subtitles, finds the swear words, silences those lines in the audio, and saves a new MKV,
named after the movie (for example `The Prestige (cleaned).mkv`), with two subtitle tracks:

- **Full Movie:** every subtitle line, with swear words shown as `****`
- **Mute Context:** only the muted lines, so you can see what was said, starred out

Everything runs on your own computer and your movie is never uploaded. The only thing sent out is
the movie's name, to IMDb's title search, so the cleaned copy gets the movie's official name.

## How it works

1. Drop an MP4 (or MKV) on **Clean Cut.app**, or double-click the app and choose a movie.
2. Clean Cut picks the English audio track and finds subtitles, in this order (you can pick one yourself;
   if the movie has no subtitles at all, it goes straight to making them from the audio):
   1. **Built into the movie:** its own English subtitles, text first, then Blu-ray/DVD picture subtitles (see below).
   2. **A subtitle file** that goes with the movie (see below).
   3. **Made from the audio:** see below. This is the last resort because it's the slowest.
3. It scans the subtitles for swear words.
4. It shows you every word it caught, so you can keep any of them (see below).
5. Each subtitle line that contains a swear word is silenced for as long as it is on screen.
6. A new file, `<Movie Name> (cleaned).mkv` (or `.mp4`, see Settings), is saved next to the original. The video isn't
   re-encoded, so quality is unchanged and it finishes quickly.

MKV files play in VLC, IINA, Infuse, Plex and most TVs, but not in QuickTime Player.

## Checking the words before saving

After the scan, Clean Cut shows every line with a word it caught, God, Jesus, Christ
(including "Chrissake") and Lord included, with each caught word as a button. **They all start on
Mute.** Click a word to keep it, or click a word in the row at the top to switch it everywhere
(Mute all and Keep all work too). Then click **Save the clean copy**. A kept word isn't starred
out in the subtitles, and a line with only kept words isn't silenced. If a line also has a word
you left on Mute, the line still goes silent. "Jeez", "Geez" and "crap" are never muted.

## Using your own subtitle file

Clean Cut finds a subtitle file that goes with the movie on its own, if the movie has no
English subtitles built in. It looks for:

```
The Prestige.mp4
The Prestige.srt             (also The Prestige.en.srt, The Prestige.English.srt ...)
The Prestige.1080p.srt       (anything that starts with the movie's file name)
Subs/English.srt             (a Subs or Subtitles folder, like many downloads have)
```

or the only subtitle file in a folder that holds just that one movie. Forced and
non-English files are skipped. You can also pick **Choose a subtitle file...** in the
Subtitles menu.

`.srt`, `.vtt`, `.ass` and `.ssa` files work, in any text encoding. Clean Cut checks the file
against the movie's sound and lines it up if it's early, late or made for a copy at a
different frame rate. If it can't confirm the timing, it uses the file as it is and tells
you to check the muted lines.

## Picture subtitles (Blu-ray and DVD)

Many Blu-ray and DVD rips have subtitles stored as pictures (PGS or VobSub) instead of text.
Clean Cut reads the words in each picture with the computer's built-in text recognition, then
cleans the movie as usual. It takes about a minute or two for a full movie. Text subtitles are
still used first when a movie has both. A word can be misread now and then (more often on
blurry DVD subtitles), so check the muted lines.

## Movies without subtitles

If the movie has no English subtitles built in and no subtitle file goes with it, Clean Cut
makes subtitles from the audio.
It listens to the movie with [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and writes
English subtitles, then cleans the movie as usual. It runs on your Mac. The first time, it
downloads a speech model (about 490 MB). Subtitles made for a movie are kept, so cleaning it
again is quick.

You can also pick this option for a movie whose built-in subtitles are poor.

## Settings

Click **Settings** at the top right of the Clean Cut window. Changes save as you go and apply
to the next movie you clean.

- **Words:** the list is hidden until you click **Show the word list**, and even then the
  words are starred out (f**k, sh*t ...). Set each one to Mute or Allow; everything starts on
  Mute. "Crap", "jeez" and "geez" aren't on the list: they're never muted. Two switches cover groups of words:
  **sexual words** (sex, sexy, horny, porn, boobs, tits, penis, blowjob and more) and
  **mild words** (frick, fricking, frigging, freaking, effing). Both start on Mute.
- **"Dick" as a name:** on by default, so "Dick" with a capital D (Dick Van Dyke, Moby Dick)
  is left alone. Lower-case "dick" follows the Words setting.
- **More words to mute:** your own list, separated by commas.
- **How it mutes:** the whole subtitle line (default) or just the word, and how much extra
  silence goes around a muted line.
- **Saved movie:** MKV (default) or MP4. The clean copy has only two subtitle tracks, Full Movie
  and Mute Context; the movie's own (uncensored) subtitle tracks are left out.

Settings are kept in `~/Library/Application Support/CleanCut/settings.json`. The command line
uses them too.

## Windows

Download `Clean-Cut-Setup.exe` from the [latest release](../../releases/latest) and open it.
Everything Clean Cut needs (ffmpeg, whisper.cpp, Windows' own text recognition for picture
subtitles) is included, so there's nothing else to install. It installs just for you, with no
administrator password, and adds Clean Cut to the Start menu (and, if you leave the boxes
ticked, the desktop and a **Clean with Clean Cut** entry when you right-click a movie).

The installer isn't signed with a paid certificate, so the first time Windows may say
"Windows protected your PC". Click **More info**, then **Run anyway**. Clean Cut opens in your
web browser, just like on the Mac. Settings are kept in `%LOCALAPPDATA%\CleanCut`.

The Windows version is built and tested by GitHub on a Windows computer every release (see
`.github/workflows/windows.yml` and the `windows` folder).

## What you need (Mac)

- A Mac
- **Python 3**: [python.org/downloads/macos](https://www.python.org/downloads/macos/)
- **ffmpeg**: install [Homebrew](https://brew.sh), then run `brew install ffmpeg`
- Optional, for movies without text subtitles: **whisper.cpp**, installed with
  `brew install whisper-cpp`

## Install (Mac)

**Option 1: download the app.** Get `Clean-Cut.zip` from the
[latest release](../../releases/latest), unzip it and move **Clean Cut.app** to Applications.
The app isn't notarized by Apple, so the first time, **right-click it and choose Open**, then
click Open again. If macOS says the app is damaged, run this once in Terminal:

```bash
xattr -cr "/Applications/Clean Cut.app"
```

**Option 2: build it yourself.** Download this repository and double-click
**Build Clean Cut.command**. It checks for Python and ffmpeg, then builds **Clean Cut.app** in
the same folder.

## Cancel

**Cancel** stops a movie at any point (reading subtitles, checking timing, making
subtitles, choosing God/Jesus lines or saving), and no half-finished file is left behind.

## Command line

The engine also works on its own:

```bash
python3 mute_profanity_v3_fixed.py movie.mp4 --dry-run      # list what would be muted
python3 mute_profanity_v3_fixed.py movie.mp4                # make "Movie (cleaned).mkv"
python3 mute_profanity_v3_fixed.py movie.mp4 --list-tracks  # show audio and subtitle tracks
python3 mute_profanity_v3_fixed.py movie.mp4 --skip-words hell,damn
python3 mute_profanity_v3_fixed.py movie.mp4 --add-words "frick,heck"
python3 mute_profanity_v3_fixed.py movie.mp4 --word-only    # mute just the word, not the whole line
python3 mute_profanity_v3_fixed.py movie.mp4 --generate-subs  # make subtitles from the audio
python3 mute_profanity_v3_fixed.py movie.mp4 --sub-file movie.srt  # use this subtitle file (lined up to the sound)
```

## Note

Clean Cut is meant for personal use with movies you own.
