<img src="icon/clean_cut_icon.png" width="128" alt="Clean Cut app icon">

# Clean Cut

A Mac app that makes a family-friendly copy of a movie. It reads the movie's English
subtitles, finds the swear words, silences those lines in the audio, and saves a new MKV,
named after the movie (for example `The Prestige (cleaned).mkv`), with two subtitle tracks:

- **Full Movie:** every subtitle line, with swear words shown as `****`
- **Mute Context:** only the muted lines, so you can see what was said, starred out

Everything runs on your own Mac and your movie is never uploaded. The only thing sent out is
the movie's name, to IMDb's title search, so the cleaned copy gets the movie's official name.

## Use it online (no install)

**[jackatwood.github.io/clean-cut/app](https://jackatwood.github.io/clean-cut/app/)** runs Clean Cut right in your
browser. The movie is never uploaded: it's cleaned inside the browser tab and saved to your Downloads.

- It uses the movie's own English subtitles, or a subtitle file you drop along with the movie
  (`Movie.srt`, `Movie.en.srt`, or a folder with `Subs/English.srt`). The file is checked against the sound
  and lined up if its timing is off.
- Picture subtitles (Blu-ray PGS and DVD VobSub) work too: it reads the words in each picture with
  [Tesseract](https://github.com/naptha/tesseract.js), which adds about a minute for a full movie and downloads
  about 7 MB the first time. A word can be misread now and then (more often on blurry DVD subtitles), so check the
  muted lines.
- After the scan you choose which lines with God, Jesus, Christ or Lord to keep, like the Mac app.
- Settings are kept in your browser. The word list is hidden until you click **Show the word list**, and
  the words are starred out. "Crap" and "jeez" are never muted.
- It can't make subtitles from the sound, and it works best for movies up to about 2 GB. For bigger
  movies or movies with no subtitles at all, use the Mac app.

## How it works

1. Drop an MP4 (or MKV) on **Clean Cut.app**, or double-click the app and choose a movie.
2. Clean Cut picks the English audio track and finds subtitles, in this order (you can pick one yourself;
   if the movie has no subtitles at all, it goes straight to making them from the audio):
   1. **Built into the movie:** its own English text subtitles.
   2. **A subtitle file** that goes with the movie (see below).
   3. **Made from the audio:** see below. This is the last resort because it's the slowest.
3. It scans the subtitles for swear words.
4. If any lines have God, Jesus, Christ or Lord, it lists them so you can choose (see below).
5. Each subtitle line that contains a swear word is silenced for as long as it is on screen.
6. A new file, `<Movie Name> (cleaned).mkv` (or `.mp4`, see Settings), is saved next to the original. The video isn't
   re-encoded, so quality is unchanged and it finishes quickly.

MKV files play in VLC, IINA, Infuse, Plex and most TVs, but not in QuickTime Player.

## God, Jesus, Christ and Lord

After the scan, Clean Cut lists every line in the movie that has God, Jesus, Christ
(including "Chrissake") or Lord in it,
with the word highlighted. **They're all set to Mute.** Switch any line you want to hear to
**Keep** (or use Keep all), then click **Save the clean copy**. A kept line isn't silenced
and its words aren't starred out in the subtitles. "Jeez" and "Geez" aren't on this list:
they have their own switch in Settings, set to Allow.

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

## Movies without subtitles

If the movie has no English text subtitles (or only picture subtitles, PGS/VobSub, common on
Blu-ray rips) and no subtitle file goes with it, Clean Cut makes subtitles from the audio.
It listens to the movie with [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and writes
English subtitles, then cleans the movie as usual. It runs on your Mac. The first time, it
downloads a speech model (about 490 MB). Subtitles made for a movie are kept, so cleaning it
again is quick.

You can also pick this option for a movie whose built-in subtitles are poor.

## Settings

Click **Settings** at the top right of the Clean Cut window. Changes save as you go and apply
to the next movie you clean.

- **Words:** set each swear word to Mute or Allow. Everything starts on Mute except **crap**
  and **jeez** (Jeez, Geez), which start on Allow. Two switches cover groups of words:
  **sexual words** (sex, sexy, horny, porn, boobs, tits, penis, blowjob and more) and
  **mild words** (frick, fricking, frigging, freaking, effing). Both start on Mute.
- **"Dick" as a name:** on by default, so "Dick" with a capital D (Dick Van Dyke, Moby Dick)
  is left alone. Lower-case "dick" follows the Words setting.
- **More words to mute:** your own list, separated by commas.
- **How it mutes:** the whole subtitle line (default) or just the word, and how much extra
  silence goes around a muted line.
- **Saved movie:** MKV (default) or MP4, and whether to also keep the movie's own (uncensored)
  subtitle tracks.

Settings are kept in `~/Library/Application Support/CleanCut/settings.json`. The command line
uses them too.

## What you need

- A Mac
- **Python 3**: [python.org/downloads/macos](https://www.python.org/downloads/macos/)
- **ffmpeg**: install [Homebrew](https://brew.sh), then run `brew install ffmpeg`
- Optional, for movies without text subtitles: **whisper.cpp**, installed with
  `brew install whisper-cpp`

## Install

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
python3 mute_profanity_v3_fixed.py movie.mp4 --skip-words hell,crap
python3 mute_profanity_v3_fixed.py movie.mp4 --add-words "frick,heck"
python3 mute_profanity_v3_fixed.py movie.mp4 --word-only    # mute just the word, not the whole line
python3 mute_profanity_v3_fixed.py movie.mp4 --generate-subs  # make subtitles from the audio
python3 mute_profanity_v3_fixed.py movie.mp4 --sub-file movie.srt  # use this subtitle file (lined up to the sound)
```

## Note

Clean Cut is meant for personal use with movies you own.
