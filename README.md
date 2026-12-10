<img src="icon/clean_cut_icon.png" width="128" alt="Clean Cut app icon">

# Clean Cut

A Mac app that makes a family-friendly copy of a movie. It gets English subtitles for the
movie, finds the swear words, silences those lines in the audio, and saves a new MP4 with
two subtitle tracks:

- **Full Movie:** every subtitle line, with swear words shown as `****`
- **Mute Context:** only the muted lines, so you can see what was said, starred out

Everything runs on your own Mac and your movie is never uploaded. The only thing sent out is
a subtitle lookup on OpenSubtitles (the movie's name and a fingerprint of the file).

## How it works

1. Drop an MP4 (or MKV) on **Clean Cut.app**, or double-click the app and choose a movie.
2. Clean Cut picks the English audio track and gets subtitles, in this order (you can pick one yourself):
   1. **From the internet:** English subtitles from OpenSubtitles. Ones made for your exact file
      are tried first. Each download is checked against the movie's sound and lined up if it's
      a little early, late or made for a different frame rate. If it doesn't fit, it isn't used.
   2. **Built into the movie:** its own English text subtitles.
   3. **Made from the audio:** see below. This is the last resort because it's the slowest.
3. It scans the subtitles for swear words.
4. Each subtitle line that contains one is silenced for as long as it is on screen.
5. A new file, `<movie name>.clean.mp4`, is saved next to the original. The video isn't
   re-encoded, so quality is unchanged and it finishes quickly.

## Subtitles from the internet

This needs a free OpenSubtitles API key, pasted into Clean Cut once:

1. Make a free account at [opensubtitles.com](https://www.opensubtitles.com).
2. Go to [opensubtitles.com/consumers](https://www.opensubtitles.com/en/consumers), create a
   "consumer" (any name, such as Clean Cut) and copy its API key.
3. Paste it into the **Subtitles from the internet** box at the bottom of the Clean Cut window.

The key is kept on your Mac in `~/Library/Application Support/CleanCut/settings.json`.
Without a key, Clean Cut skips this step. OpenSubtitles limits how many subtitles can be
downloaded a day; if the limit is reached, Clean Cut moves on to the next choice.

## Movies without subtitles

If nothing fits online and the movie has no English text subtitles (or only picture subtitles,
PGS/VobSub, common on Blu-ray rips), Clean Cut makes them from the audio. Clean Cut listens to the movie with
[whisper.cpp](https://github.com/ggml-org/whisper.cpp) and writes English subtitles, then
cleans the movie as usual. It runs on your Mac. The first time, it downloads a speech model
(about 490 MB). Subtitles made for a movie are kept, so cleaning it again is quick.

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
python3 mute_profanity_v3_fixed.py movie.mp4                # make movie.clean.mp4
python3 mute_profanity_v3_fixed.py movie.mp4 --list-tracks  # show audio and subtitle tracks
python3 mute_profanity_v3_fixed.py movie.mp4 --skip-words hell,crap
python3 mute_profanity_v3_fixed.py movie.mp4 --add-words "frick,heck"
python3 mute_profanity_v3_fixed.py movie.mp4 --word-only    # mute just the word, not the whole line
python3 mute_profanity_v3_fixed.py --opensubtitles-key YOURKEY  # save your OpenSubtitles key
python3 mute_profanity_v3_fixed.py movie.mp4 --no-online      # skip the internet
python3 mute_profanity_v3_fixed.py movie.mp4 --generate-subs  # make subtitles from the audio
```

## Note

Clean Cut is meant for personal use with movies you own.
