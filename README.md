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
2. Clean Cut picks the English audio track and finds subtitles, in this order (you can pick one yourself;
   if the movie has no subtitles at all, it goes straight to making them from the audio):
   1. **Built into the movie:** its own English subtitles, text first, then Blu-ray/DVD picture subtitles (see below).
   2. **A subtitle file** that goes with the movie (see below).
   3. **Made from the audio:** see below. This is the last resort because it's the slowest.
3. It scans the subtitles for swear words.
4. AI checks which of them really need muting, and you can change any choice (see below).
5. Each subtitle line that contains a swear word is silenced for as long as it is on screen.
6. A new file, `<Movie Name> (cleaned).mkv` (or `.mp4`, see Settings), is saved next to the original. The video isn't
   re-encoded (unless you cut scenes), so quality is unchanged and it finishes quickly.

MKV files play in VLC, IINA, Infuse, Plex and most TVs, but not in QuickTime Player.

## The AI check

Not every caught word needs muting ("Thank God you're here" is fine), so Clean Cut decides for you:

- Every caught word goes to your Mac's own AI (Apple Intelligence), which reads the line and the
  ones around it. Nothing leaves your Mac. This takes a second or two per word.
- Built-in rules give a second opinion: strong swears and "oh my God" are muted, "thank God" and
  "God bless you" are left in. If the AI disagrees, the rule wins and the line is marked not sure.
- "Oh Lord", "jeez" and "crap" are never muted.

Then you see every caught line with the reason: **Religious lines** first, then **Not sure, please
check**, then **Left in** and **Muted**. Save
straight away, or click any word to change it (a word in the top row switches everywhere). If a
line has a word left on Mute, the whole line still goes silent.

The AI can make mistakes, so a quick look at the top two groups is worthwhile. It needs an Apple
silicon Mac with macOS 26 or newer and Apple Intelligence turned on. Without it, only the
rules are used, words they can't settle are muted, and the app says so.

## Cutting scenes out

Before you press **Clean this movie**, open **Cut scenes out** and type the times, or upload a text
file of them, one per line:

```
12:30-13:05
1:02:03-1:02:40
```

`12:30` means 12 minutes 30 seconds; use the original movie's times. Those parts are removed,
picture and sound, and the subtitles move to match. Cutting works even if the movie has no swear
words. It has to save the picture again, so it takes longer, and chapter marks are left out.
HDR movies stay 10-bit, but Dolby Vision extras are lost.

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
Clean Cut reads the words in each picture with your Mac's built-in text recognition, then
cleans the movie as usual. It takes about a minute or two for a full movie. Text subtitles are
still used first when a movie has both. A word can be misread now and then (more often on
blurry DVD subtitles), so check the muted lines.

## Movies without subtitles

If the movie has no English subtitles built in and no subtitle file goes with it, Clean Cut
makes subtitles from the audio.
It listens to the movie with [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and writes
English subtitles, then cleans the movie as usual. It runs on your Mac.

To catch words that are hard to hear, it listens three times:

1. Whisper large-v3-turbo listens to the dialogue, with the sound cleaned up first: the
   centre channel on 5.1 sound (where film dialogue lives), the speech frequencies only, and
   the volume evened out so quiet lines aren't lost next to loud music and explosions.
2. Whisper small.en listens to the movie's own sound.
3. Whisper small.en listens again to the cleaned-up dialogue, starting 15 seconds later so
   it hears each scene in different chunks.

The first listen gives the subtitles. Any swear word the other two hear that the first one
missed is added, so it's muted. Where the big model gets stuck repeating a line (it can in
loud scenes), the second listen's lines are used for that stretch. Allow about 10 minutes
per hour of movie. The first time, it downloads the two speech models (about 1.1 GB).
Subtitles made for a movie are kept, so cleaning it again is quick.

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
python3 mute_profanity_v3_fixed.py movie.mp4 --skip-words hell,damn
python3 mute_profanity_v3_fixed.py movie.mp4 --add-words "frick,heck"
python3 mute_profanity_v3_fixed.py movie.mp4 --word-only    # mute just the word, not the whole line
python3 mute_profanity_v3_fixed.py movie.mp4 --generate-subs  # make subtitles from the audio
python3 mute_profanity_v3_fixed.py movie.mp4 --sub-file movie.srt  # use this subtitle file (lined up to the sound)
```

## Note

Clean Cut is meant for personal use with movies you own.
