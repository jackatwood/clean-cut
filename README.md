<img src="icon/clean_cut_icon.png" width="128" alt="Clean Cut app icon">

# Clean Cut

A Mac app that makes a family-friendly copy of a movie. It reads the movie's English
subtitles, finds the swear words, silences those lines in the audio, and saves a new MKV,
named after the movie (for example `The Prestige (cleaned).mkv`), with two subtitle tracks:

- **Full Movie:** every subtitle line, with swear words shown as `****`
- **Mute Context:** only the muted lines, so you can see what was said, starred out

Everything runs on your own Mac and your movie is never uploaded. The only thing sent out is
the movie's name, to IMDb's title search, so the cleaned copy gets the movie's official name.

## How it works

1. Drop an MP4 (or MKV) on **Clean Cut.app**, or double-click the app and choose a movie.
2. Clean Cut picks the English audio track and finds subtitles, in this order (you can pick one yourself):
   1. **Built into the movie:** its own English text subtitles.
   2. **A subtitle file in the same folder** (see below).
   3. **Made from the audio:** see below. This is the last resort because it's the slowest.
3. It scans the subtitles for swear words.
4. Each subtitle line that contains one is silenced for as long as it is on screen.
5. A new file, `<Movie Name> (cleaned).mkv`, is saved next to the original. The video isn't
   re-encoded, so quality is unchanged and it finishes quickly.

MKV files play in VLC, IINA, Infuse, Plex and most TVs, but not in QuickTime Player.

## Using your own subtitle file

Put the subtitle file in the same folder as the movie and give it the movie's name:

```
The Prestige.mp4
The Prestige.srt        (or The Prestige.en.srt)
```

`.srt`, `.vtt`, `.ass` and `.ssa` files work. Clean Cut checks the file against the movie's
sound and lines it up if it's a little early, late or made for a copy at a different frame
rate. If it can't confirm the timing, it uses the file as it is and tells you to check the
muted lines.

## Movies without subtitles

If the movie has no English text subtitles (or only picture subtitles, PGS/VobSub, common on
Blu-ray rips) and there's no subtitle file next to it, Clean Cut makes subtitles from the audio.
It listens to the movie with [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and writes
English subtitles, then cleans the movie as usual. It runs on your Mac. The first time, it
downloads a speech model (about 490 MB). Subtitles made for a movie are kept, so cleaning it
again is quick.

You can also pick this option for a movie whose built-in subtitles are poor.

## God, Jesus and Christ

These are muted only when used as swear words, not when used respectfully.

| Muted | Kept |
|---|---|
| Oh my God! · God! · For God's sake · Good God! | God bless you · God is good · Thank God |
| Jesus! · Jesus Christ! · Christ! · Jeez | Pray to God · In God we trust · Son of God |
| I swear to God · Dear God · God damn it | Jesus loves you · Jesus Christ is Lord · the gods |

Any use not covered by the "Kept" list is muted, to be safe. The full list is `KEEP_PHRASES`
near the top of `mute_profanity_v3_fixed.py`. Add a line there to keep another phrase.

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
```

## Note

Clean Cut is meant for personal use with movies you own.
