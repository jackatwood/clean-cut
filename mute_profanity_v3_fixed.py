#!/usr/bin/env python3
"""
Clean Cut - mute swear words in a movie using its subtitles.

Where the subtitles come from, in order:
  1. English text subtitles built into the movie.
  2. A subtitle file that goes with the movie (Movie.srt, Movie.en.srt, Subs/English.srt ...),
     checked against the movie's sound and lined up so the timing fits.
  3. Subtitles made from the audio on this Mac with whisper.cpp.
The cleaned copy is saved next to the original as "<Movie Name> (cleaned).mkv".
It finds the swear words and silences every subtitle line that contains one. Which words
are muted is set on the app's Settings page (saved in settings.json in Clean Cut's folder;
see DEFAULT_SETTINGS). Lines with God, Jesus or Christ are listed after the scan to
keep or mute (--keep-religious).
Requires ffmpeg and ffprobe.

Usage:
    python mute_profanity_v3_fixed.py movie.mkv --list-tracks
    python mute_profanity_v3_fixed.py movie.mkv --audio-track 0 --subtitle-track 1
    python mute_profanity_v3_fixed.py movie.mkv               # picks English tracks for you
    python mute_profanity_v3_fixed.py movie.mkv --dry-run
    python mute_profanity_v3_fixed.py movie.mkv --add-words "frick,heck"
    python mute_profanity_v3_fixed.py movie.mkv --skip-words hell,god
    python mute_profanity_v3_fixed.py movie.mkv --word-only   # mute just the words, not whole lines
    python mute_profanity_v3_fixed.py movie.mkv --generate-subs  # make subtitles from the audio
    python mute_profanity_v3_fixed.py movie.mkv --srt movie.srt  # use this subtitle file exactly as it is

Track numbers are zero-based within their own type: audio track 0 is the first audio
stream, subtitle track 0 is the first subtitle stream (see --list-tracks).
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request

# Subtitle timing only says roughly WHEN a word is spoken, so mute a bit early and a bit late.
LEAD_PAD = 0.60
TAIL_PAD = 0.50
CUE_SLACK = 0.40   # never reach more than this far outside the subtitle line's own time span
# By default the whole subtitle line is silenced, which never misses a word.
WHOLE_LINE = True
LINE_PAD = 0.25    # extra seconds of silence before and after a muted line


def _loose(word):
    """'fuck' -> f+u+c+k+  so stretched spellings like 'fuuuck' still match."""
    return "".join(re.escape(c) + "+" for c in word)


def _root(word):
    """Match the root anywhere inside a word, grabbing the whole token
    (motherfucker, bullshitter, dipshit, goddamnit, fuckin', ...)."""
    return r"\w*" + _loose(word) + r"\w*"


# Each rule has a name you can pass to --skip-words.
RULES = {
    # roots: caught inside any compound or variation
    "fuck": _root("fuck"),
    "shit": r"\w*s+h+i+t+(?!ake)\w*",   # but not "shiitake"
    # Avoid the well-known false positive in the place name "Scunthorpe".
    "cunt": r"\w*(?<!s)c+u+n+t+\w*",
    "bitch": _root("bitch"),
    "bastard": _root("bastard"),
    "whore": _root("whore"),
    "slut": _root("slut"),
    "damn": _root("damn"),
    "dammit": _root("damit"),      # dammit / damnit / damit
    "goddam": _root("goddam"),     # goddamn / goddammit / goddamit
    # whole-word rules (so "class", "assassin", "cocktail", "hello" are safe)
    "ass": r"\b(?:dumb|bad|jack|smart|kick|fat|hard|lazy|wise|half|tight|dead)?"
           r"a+s{2,}(?:es|holes?|hats?|wipes?|faces?)?\b",
    "arse": r"\ba+r+s+e+(?:holes?|s)?\b",
    "dick": r"\bd+i+c+k+(?:s|head|heads|face|ish)?\b",
    "cock": r"\bc+o+c+k+(?:s|sucker|suckers|sucking|head)?\b",
    "pussy": r"\bp+u+s+s+(?:y|ies)\b",
    "piss": r"\bp+i+s+s+\w*",
    "hell": r"\bh+e+l+l+(?:s|a|uva|ish)?\b",
    "douche": r"\bd(?:ou|oo)(?:ch|sh)(?:e|ey|ie|y|ing|bag|nozzle|canoe)\w*",   # douchebag, douchbag, dooshbag ...
    "brit": r"\b(?:bollocks|bollocking|wank(?:er|ers|ing|ed)?|tosser|twats?|pricks?"
            r"|bugger(?:s|ed|ing)?)\b",
    "slurs": r"\bn+i+g{2,}(?:e+r+|a+h*)s?\b|\bf+a+g{2,}(?:o+t+|y)s?\b",
    # sexual words
    "sexual": r"\b(?:sex(?:y|ier|iest|ual|ually|uality|es|ed|ting)?|horny|horniest"
              r"|porn(?:o|s|ography|ographic)?|orgasms?|orgasmic|boob(?:s|ies)|tits|titty|titties"
              r"|penis(?:es)?|vaginas?|vaginal|blow ?jobs?|hand ?jobs?|erections?"
              r"|masturbat\w*)\b",
    # mild stand-ins: frick, frigging, freaking, effing
    "mild": r"\b(?:fri+ck(?:s|ed|ing|in|in'|en)?|fri+g(?:s|ged|ging|gin|gin')?"
            r"|frea+k(?:ing|in|in')|eff(?:ing|in|in')?)\b",
    # (crap, jeez, geez and "Oh Lord" are never muted, so they have no rule)
    # God, Jesus and Christ: muted unless a line is kept after the scan (see religious_lines)
    "god": r"\bgod\b",
    "jesus": r"\b(?:jesus|jeezus)\b",
    "christ": r"\b(?:christ|chris+akes?|christsakes?)\b",
    # already-censored spellings in subtitles: f**k, sh*t, b*tch, a**hole
    "obscured": r"(?<!\w)(?:f[*#@$%]+(?:k\w*|ing)|sh[*#@$%]+t\w*|b[*#@$%]+tch\w*"
                r"|a[*#@$%]{2}(?:hole)?)(?!\w)",
}

# God, Jesus and Christ. They're muted unless you choose to keep a line after the scan
# (the app lists every line they're in so you can decide).
HOLY_RULES = ("god", "jesus", "christ")
_HOLY_RE = re.compile("|".join("(?:%s)" % RULES[n] for n in HOLY_RULES), re.IGNORECASE)
_DICK_NAME_RE = re.compile(r"Dick")   # capital D, rest lower case: a name (Dick Van Dyke, Moby Dick)


def is_holy(word):
    return bool(_HOLY_RE.fullmatch(word))


class ProfanityFilter:
    """Finds swear words in a line of text. Works like a regular expression (finditer,
    search, sub). keep_holy=True leaves God, Jesus and Christ alone in that line, and
    "Dick" with a capital D is left alone as a name when dick_name is on."""

    def __init__(self, pattern, dick_name=False):
        self.pattern = pattern
        self.dick_name = dick_name

    def _kept(self, m, text, keep_holy):
        """keep_holy: True keeps God/Jesus/Christ in this line; a set of lowercase
        words keeps exactly those words (chosen in the app's review step)."""
        word = m.group(0)
        if self.dick_name and _DICK_NAME_RE.fullmatch(word) and not text.isupper():
            return True
        if isinstance(keep_holy, (set, frozenset)):
            return word.lower() in keep_holy
        return bool(keep_holy) and is_holy(word)

    def finditer(self, text, keep_holy=False):
        return [m for m in self.pattern.finditer(text) if not self._kept(m, text, keep_holy)]

    def search(self, text, keep_holy=False):
        found = self.finditer(text, keep_holy)
        return found[0] if found else None

    def sub(self, repl, text, keep_holy=False):
        out, last = [], 0
        for m in self.finditer(text, keep_holy):
            out.append(text[last:m.start()])
            out.append(repl)
            last = m.end()
        out.append(text[last:])
        return "".join(out)


def religious_lines(cues, pattern):
    """Every subtitle line with God, Jesus or Christ in it, for the person to keep or mute.
    Each: {"i": line number, "start": seconds, "parts": [[text, kind]...], "also": [other
    swear words in the line]}. kind is "holy", "swear" or "" for plain text."""
    out = []
    for i, (start, end, text) in enumerate(cues):
        found = pattern.finditer(text)
        if not any(is_holy(m.group(0)) for m in found):
            continue
        parts, last = [], 0
        for m in found:
            if m.start() > last:
                parts.append([text[last:m.start()], ""])
            parts.append([m.group(0), "holy" if is_holy(m.group(0)) else "swear"])
            last = m.end()
        if last < len(text):
            parts.append([text[last:], ""])
        out.append({"i": i, "start": round(start, 2), "parts": parts,
                    "also": [m.group(0) for m in found if not is_holy(m.group(0))]})
    return out


def caught_lines(cues, pattern):
    """Every subtitle line with a word the filter caught, for the person to keep or mute word
    by word. Each: {"i": line number, "start": seconds, "parts": [[text, kind]...]}, where
    kind is "holy" (God, Jesus, Christ), "swear", or "" for plain text."""
    out = []
    for i, (start, end, text) in enumerate(cues):
        found = pattern.finditer(text)
        if not found:
            continue
        parts, last = [], 0
        for m in found:
            if m.start() > last:
                parts.append([text[last:m.start()], ""])
            parts.append([m.group(0), "holy" if is_holy(m.group(0)) else "swear"])
            last = m.end()
        if last < len(text):
            parts.append([text[last:], ""])
        out.append({"i": i, "start": round(start, 2), "parts": parts})
    return out


def kept_lines(cues, keep):
    """keep: chosen in the app, [[line number, line text, [words to keep]], ...] (or the older
    [[line number, line text]], which keeps God/Jesus/Christ). Returns {line number: what
    to keep} for lines whose text still matches, so a list made for other subtitles can't
    keep the wrong lines."""
    good = {}
    for item in keep or []:
        try:
            i, text = int(item[0]), str(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not (0 <= i < len(cues) and cues[i][2] == text):
            continue
        if len(item) > 2 and isinstance(item[2], list):
            good[i] = frozenset(str(w).lower() for w in item[2])
        else:
            good[i] = True
    return good


def _kept_in(keep, i):
    if isinstance(keep, dict):
        return keep.get(i, False)
    return i in keep


# --------------------------------------------------------------------------
# Does each caught word really need muting?
# Every caught word goes to the Mac's own AI (Apple Intelligence, through the small
# cleancut-judge helper), which reads the line and its neighbours. The rules below give a second
# opinion on clear phrases ("thank God" stays, "oh my God" goes). If the two disagree the rule
# wins, but the line is marked unsure so the review shows it first. When in doubt, it's muted.
# --------------------------------------------------------------------------
JUDGE_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cleancut_judge.swift")
_G = r"(?:god|jesus|christ)"


def _rx(*parts):
    return re.compile("|".join("(?:%s)" % p for p in parts), re.IGNORECASE)


HOLY_KEEP = _rx(r"\bthank(?:s be to|ing|ed|s)?\s+(?:you,?\s+)?(?:the good |my )?" + _G + r"\b", r"\bdear god,? (?:please|we|i) (?:watch|bless|help|protect|thank|pray|ask|come)\b", r"\bdear god,? (?:watch over|bless|thank you)\b", r"\b(?:may )?god\s+(?:please\s+)?(?:bless|rest|save the|willing|forbid)\w*",
                r"\bgod[- ]given\b", r"\b(?:pray|prays|prayed|praying|prayers?|praise|worship\w*)\s+(?:to\s+|for\s+)?" + _G + r"\b",
                r"\b(?:believes?|believed|trust|faith)\s+in\s+" + _G + r"\b", r"\bgod of\b", r"\bin god we trust\b",
                r"\bman of god\b", r"\b(?:child|children|son|house|word|hand|will|act|grace|kingdom|love) of god\b(?!,)",
                r"\b(?:god|jesus|christ) (?:loves?|died|made|created|is (?:good|great|with|love|watching))\b")
HOLY_MUTE = _rx(r"\b(?:oh|ah|aw|my|good|dear|sweet|holy|great|almighty)[ ,]+(?:my |dear |sweet |good )?" + _G + r"\b(?! (?:bless|willing|forbid|is|loves|save))",
                r"\bfor (?:the love of )?" + _G + r"(?:['\u2019]?s)?(?: sakes?)?\b(?=.{0,3}(?:sake|[,.!?]|$))|\bfor " + _G + r"['\u2019]?s sakes?\b", r"\bfor the love of " + _G + r"\b",
                r"\bchris+t?akes?\b", r"\b(?:swear|honest) to " + _G + r"\b", r"\bgod (?:knows|damn|awful)\b",
                r"\bjesus[, ]+(?:h\.? )?(?:christ|mary|god)\b(?=[,.!?]|$| almighty| and joseph)", r"\bchrist almighty\b",
                r"(?:^|[.!?\u2026\-]\s*)" + _G + r"\s*(?:[,.!?\u2026]|-|$)")
HOLY_START = _rx(r"(?:^|[.!?\u2026\-,]\s*)" + _G + r" (?=(?:it['\u2019]?s|that['\u2019]?s|what|why|who|how|where|when|i|i['\u2019]?m|you|we|he['\u2019]?s|she['\u2019]?s|they|this|look|no|yes|shut|stop|get)\b)")
HOLY_PLACE = _rx(r"\bbaby jesus\b", r"\bjesus christ (?:is|was|died|rose|loves|our)\b", r"\b(?:bible|scripture|gospels?) .{0,25}\b" + _G + r"\b")
HELL_KEEP = _rx(r"\bheaven(?:,)? (?:and|or|nor|to|from) hell\b", r"\bhell (?:and|or) heaven\b",
                r"\b(?:gates?|king|lord|ruler|fires?|flames?|depths|pits?|demons?|circles?|mouth) of hell\b", r"\bhell is (?:empty|real)\b",
                r"\b(?:demons?|devils?|sinners?|souls?) .{0,25}\bhell\b")
HELL_MUTE = _rx(r"\b(?:the|bloody|holy|oh|like|as|to|a|one) hell(?: out| of an?| yeah)?\b(?<!to hell and back)(?=.{0,3}(?:out|up|is|are|was|were|am|did|do|does|you|he|she|we|they|it|this|that|of|with|yeah|no|yes|[,.!?]|$))",
                r"\b(?:what|who|where|when|why|how|which) (?:in )?(?:the )?hell\b", r"\bget the hell\b", r"\bgo to hell\b", r"\blike hell\b", r"\bas hell\b",
                r"\bhell[ ,]+(?:yeah|yes|no|of an?)\b", r"\bhelluva\b", r"(?:^|[.!?]\s*)hell[,!.]", r"\b(?:hurts?|scared?|beat|knock\w*) .{0,12}\bhell\b")
# Words with an innocent meaning only next to one of these; otherwise they're swearing.
INNOCENT_NEAR = {
    "bitch": r"\b(?:pupp(?:y|ies)|litter|kennel|breed\w*|female dog)\b",
    "bastard": r"\b(?:king|queen|heir|inherit\w*|throne|born|illegitimate|wedlock|bastard (?:son|child|daughter))\b",
    "whore": r"\b(?:babylon|bible|scripture|brothel)\b",
    "dick": r"\b(?:private dick|detective|moby)\b",
    "pussy": r"\b(?:cat|kitty|kitten|willow|pussy ?cat)\b",
    "ass": r"\b(?:donkey|mule|ox|stable|rode|carried|saddle|bible|scripture|wild ass)\b",
    "brit": r"\b(?:needle|thorn|finger|skin|ears?|cactus|spindle)\b",
    "damn": r"\b(?:souls?|eternal\w*|church|curse|witch|hell|sinners?|the damned)\b",
}
INNOCENT_NEAR = {k: re.compile(v, re.IGNORECASE) for k, v in INNOCENT_NEAR.items()}
_RULE_RE = {k: re.compile(v, re.IGNORECASE) for k, v in RULES.items()}


def quick_verdict(word, before, line, after, at):
    """(mute?, reason) when a rule settles it, or None when only the AI can tell.
    at: where the word starts in line."""
    near = before[-60:] + " " + line + " " + after[:60]
    a = len(before[-60:]) + 1 + at
    b = a + len(word)

    def around(rx):   # the phrase has to include this very word
        return any(m.start() < b and m.end() > a for m in rx.finditer(near))
    if is_holy(word):
        if around(HOLY_KEEP):
            return False, "said in faith or thanks"
        if around(HOLY_PLACE):
            return False, "talking about faith"
        if around(HOLY_MUTE) or around(HOLY_START):
            return True, "used as an exclamation"
        return None
    if _RULE_RE["hell"].fullmatch(word):
        if around(HELL_KEEP) and not re.search(r"\b(?:the|go to) $", near[:a], re.IGNORECASE):
            return False, "means the place"
        return (True, "used as a swear") if around(HELL_MUTE) else None
    if re.fullmatch(r"cocks?", word, re.IGNORECASE):
        return None
    for rule, rx in INNOCENT_NEAR.items():
        if _RULE_RE[rule].fullmatch(word):
            plain = re.fullmatch(r"(?:bitch(?:es)?|bastards?|whores?|dicks?|puss(?:y|ies)|ass(?:es)?|pricks?|damned)",
                                 word, re.IGNORECASE)
            insult = re.search(r"(?:son of an?|\b(?:my|your|his|her|their|our|you|ya|dumb|stupid|little|kick|[,!]))\s*$", near[:a], re.IGNORECASE)
            if plain and rx.search(near) and not insult:
                return None
            return True, "always a swear"
    return True, "always a swear"


def find_judge():
    """The AI line checker: shipped in the app, or built once from cleancut_judge.swift."""
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cleancut-judge")
    if os.access(here, os.X_OK):
        return here
    built = os.path.join(CLEANCUT_HOME, "cleancut-judge")
    if os.access(built, os.X_OK) and (not os.path.isfile(JUDGE_SOURCE)
                                      or os.path.getmtime(built) >= os.path.getmtime(JUDGE_SOURCE)):
        return built
    if os.path.isfile(JUDGE_SOURCE) and shutil.which("swiftc"):
        os.makedirs(CLEANCUT_HOME, exist_ok=True)
        try:
            run(["swiftc", "-O", "-parse-as-library", "-target", "arm64-apple-macos13.0", JUDGE_SOURCE, "-o", built])
            return built
        except subprocess.CalledProcessError:
            pass
    return None


def judge_lines(cues, pattern, progress=None):
    """Have the AI check every caught word. Returns ({line number: {word: {"keep": bool,
    "why": text, "by": "rule" or "ai", "unsure": bool, "faith": bool}}}, note), where note says
    if the AI couldn't be used."""
    ask = []
    for i, (_, _, text) in enumerate(cues):
        before = cues[i - 1][2] if i else ""
        after = cues[i + 1][2] if i + 1 < len(cues) else ""
        for m in pattern.finditer(text):
            ask.append({"id": len(ask), "i": i, "word": m.group(0), "line": text, "before": before, "after": after,
                        "rule": quick_verdict(m.group(0), before, text, after, m.start())})
    note, answers = "", {}
    if ask:
        judge, proc = find_judge(), None
        if not judge:
            note = "the AI checker isn't available on this Mac"
        else:
            cbk = getattr(_WATCH, "callback", None)
            try:
                with tempfile.TemporaryFile("w+", encoding="utf-8") as f:
                    f.write("".join(json.dumps(a) + "\n" for a in ask))
                    f.seek(0)
                    proc = subprocess.Popen([judge], stdin=f, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            text=True, encoding="utf-8", errors="replace", start_new_session=True)
                    if cbk:
                        cbk(proc)
                    for line in proc.stdout:
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        if "unavailable" in r:
                            note = r["unavailable"]
                            break
                        answers[r.get("id")] = r
                        if progress:
                            progress(len(answers), len(ask))
                    proc.stdout.close()
                    proc.wait()
            except OSError:
                note = "the AI checker needs a Mac with Apple silicon"
            finally:
                if cbk:
                    cbk(None)
    if ask and not note and not answers:
        note = "it stopped without answering"
    out = {}
    for a in ask:
        d, words = _settle(a["word"], a["rule"], answers.get(a["id"]) or {}), out.setdefault(a["i"], {})
        old = words.get(a["word"].lower())
        if old:   # the same word twice in a line: it's kept only if it's fine both times
            first, second = (d, old) if old["keep"] and not d["keep"] else (old, d)
            d = dict(first, unsure=old["unsure"] or d["unsure"], faith=first["faith"] or second["faith"])
        words[a["word"].lower()] = d
    return out, note


def _settle(word, rule, answer):
    """Put the AI's answer and the rule's (either can be missing) together."""
    faith = is_holy(word) or answer.get("use") == "faith or thanks"
    if "mute" not in answer:
        keep, why = (not rule[0], rule[1]) if rule else (False, "muted to be safe")
        return {"keep": keep, "why": why + " (the AI couldn't check this one)", "by": "rule", "unsure": True, "faith": faith}
    why = str(answer.get("why") or "").strip()[:120]
    ai_keep = answer["mute"] is False
    if ai_keep and re.search(r"surprise|shock|exclam|annoy|frustrat|anger|discomfort|disbelief|emphasi|insult|curs(?:e|ing)|slang",
                             why, re.IGNORECASE):
        ai_keep = False   # its own reason says it's an exclamation or an insult
    if rule is None:      # no rule to back the AI up
        return {"keep": ai_keep, "why": why, "by": "ai", "unsure": True, "faith": faith}
    if ai_keep == (not rule[0]):
        return {"keep": ai_keep, "why": why or rule[1], "by": "ai", "unsure": False, "faith": faith}
    return {"keep": not rule[0], "why": "%s, but the AI would %s it" % (rule[1], "keep" if ai_keep else "mute"),
            "by": "rule", "unsure": True, "faith": faith}


# --------------------------------------------------------------------------
# Cutting whole scenes out, from timestamps like 12:30-13:05
# --------------------------------------------------------------------------
_CUT_RE = re.compile(r"(\d+(?::\d{1,2}){1,2}(?:[.]\d+)?)\s*(?:-+>?|\u2013|\u2014|to|until)\s*(\d+(?::\d{1,2}){1,2}(?:[.]\d+)?)", re.IGNORECASE)


def parse_cuts(text):
    """"12:30-13:05" (minutes:seconds) or "1:02:03-1:02:40" (hours too), one per line or
    separated by commas; words after a time are ignored as notes. Returns merged [[start, end]].
    Raises ValueError with a plain message for anything it can't read."""
    def sec(t):
        parts = t.split(":")
        if any(float(p) >= 60 for p in parts[1:]):
            raise ValueError("%s isn't a real time: seconds go up to 59." % t)
        n = 0.0
        for p in parts:
            n = n * 60 + float(p)
        return n
    cuts = []
    for line in re.split(r"[\n\r]+", str(text or "")):
        line = line.strip().strip("\ufeff").strip()
        if not line or line.startswith("#"):
            continue
        for piece in re.split(r"[,;]", line):
            piece = piece.strip()
            found = list(_CUT_RE.finditer(piece))
            if not found:
                if re.search(r"\d+:\d", piece) or piece == line:
                    raise ValueError("Couldn't read \u201c%s\u201d. Write each one like 12:30-13:05." % piece[:60])
                continue
            if len(re.findall(r"\d+(?::\d{1,2})+", piece)) != 2 * len(found):
                raise ValueError("Couldn't read \u201c%s\u201d. Write each one like 12:30-13:05." % piece[:60])
            for m in found:
                a, b = sec(m.group(1)), sec(m.group(2))
                if b <= a:
                    raise ValueError("%s ends before it starts." % m.group(0))
                cuts.append((a, b))
    return merge(cuts)


def fit_cuts(cuts, duration):
    """Cuts checked against the movie's length."""
    for a, b in cuts:
        if duration and a >= duration:
            raise ValueError("%s is past the end of the movie (%s)." % (fmt_ts(a)[:8], fmt_ts(duration)[:8]))
    cuts = [[a, min(b, duration) if duration else b] for a, b in cuts]
    if duration and sum(b - a for a, b in cuts) > duration - 1:
        raise ValueError("Those timestamps would cut the whole movie.")
    return cuts


def shift_time(t, cuts):
    """Where moment t of the original lands once the cuts are taken out."""
    return t - sum(min(b, t) - a for a, b in cuts if a < t)


def cut_cues(cues, cuts):
    """Subtitles for the cut movie: moved earlier, and lines that were cut dropped."""
    out = []
    for a, b, text in cues:
        a2, b2 = shift_time(a, cuts), shift_time(b, cuts)
        if b2 - a2 > (0.15 if cuts else -1):
            out.append((a2, b2, text))
    return out


def video_encoder(v, size, duration):
    """Cutting means saving the picture again (the Mac's video chip does it). Same kind of
    video as the original, at a bit more than its bitrate, so it looks the same."""
    deep = "10" in (v.get("pix_fmt") or "") or "12" in (v.get("pix_fmt") or "")
    hevc = deep or v.get("codec_name") not in ("h264", "mpeg4", "mpeg2video")
    try:
        rate = float(v.get("bit_rate") or 0) or 8.0 * size / duration
    except (TypeError, ValueError, ZeroDivisionError):
        rate = 8e6
    rate = int(min(60e6, max(2.5e6, rate * 1.3)))
    out = (["-c:v", "hevc_videotoolbox", "-tag:v", "hvc1"] + (["-profile:v", "main10", "-pix_fmt", "p010le"] if deep
           else ["-pix_fmt", "yuv420p"])) if hevc else ["-c:v", "h264_videotoolbox", "-profile:v", "high", "-pix_fmt", "yuv420p"]
    return out + ["-b:v", str(rate), "-maxrate", str(rate * 2), "-bufsize", str(rate * 2), "-allow_sw", "1"]


TIME_RE = re.compile(
    r"(?:(\d+):)?(\d+):(\d+)[,.](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[,.](\d+)"
)


def say(msg):
    print(msg, flush=True)


_WATCH = threading.local()


def watch_processes(callback):
    """callback(process) is told about every program this thread starts (and callback(None)
    when it ends), so the app can stop it the moment Cancel is pressed."""
    _WATCH.callback = callback


def script_flag():
    """ffmpeg 7 and newer read a filter from a file with -/filter_complex; older ones need
    -filter_complex_script (which the newest builds no longer accept)."""
    try:
        first = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True,
                               errors="replace").stdout.split("\n")[0]
        m = re.search(r"version n?(\d+)\.", first)
        if m and int(m.group(1)) < 7:
            return "-filter_complex_script"
    except OSError:
        pass
    return "-/filter_complex"


def run(cmd, **kw):
    callback = getattr(_WATCH, "callback", None)
    if callback is None:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, errors="replace", **kw)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, errors="replace",
                            start_new_session=True, **kw)
    callback(proc)
    try:
        out, err = proc.communicate()
    finally:
        callback(None)
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, 0, out, err)


def to_seconds(h, m, s, ms):
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json",
               "-show_streams", path]).stdout
    return json.loads(out)["streams"]


def media_duration(path):
    """Return container duration in seconds, or None if unavailable."""
    out = run(["ffprobe", "-v", "error", "-show_format",
               "-print_format", "json", path]).stdout
    value = json.loads(out).get("format", {}).get("duration")
    try:
        duration = float(value)
        return duration if duration > 0 else None
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Listing the tracks inside the file
# --------------------------------------------------------------------------
IMAGE_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub",
                    "dvb_teletext", "pgssub", "vobsub"}
_EN_CODES = {"en", "eng", "en-us", "en-gb", "en-ca", "en-au", "en-nz"}
_UNKNOWN_LANG = ("", "und", "unk", "unknown", "mis", "zxx")

LANGUAGES = {
    "eng": "English", "en": "English", "spa": "Spanish", "es": "Spanish",
    "fre": "French", "fra": "French", "fr": "French", "ger": "German", "deu": "German",
    "de": "German", "ita": "Italian", "it": "Italian", "por": "Portuguese",
    "pt": "Portuguese", "rus": "Russian", "ru": "Russian", "jpn": "Japanese",
    "ja": "Japanese", "chi": "Chinese", "zho": "Chinese", "zh": "Chinese",
    "kor": "Korean", "ko": "Korean", "ara": "Arabic", "hin": "Hindi", "dut": "Dutch",
    "nld": "Dutch", "swe": "Swedish", "nor": "Norwegian", "dan": "Danish",
    "fin": "Finnish", "pol": "Polish", "tur": "Turkish", "heb": "Hebrew",
    "gre": "Greek", "ell": "Greek", "cze": "Czech", "ces": "Czech", "hun": "Hungarian",
    "tha": "Thai", "vie": "Vietnamese", "ind": "Indonesian",
}
AUDIO_CODECS = {
    "ac3": "Dolby Digital", "eac3": "Dolby Digital Plus", "dts": "DTS",
    "truehd": "Dolby TrueHD", "aac": "AAC", "mp3": "MP3", "flac": "FLAC",
    "opus": "Opus", "vorbis": "Vorbis", "alac": "ALAC",
}
SUB_CODECS = {
    "subrip": "SRT", "srt": "SRT", "ass": "ASS", "ssa": "SSA", "webvtt": "WebVTT",
    "mov_text": "MP4 text", "text": "Text", "hdmv_pgs_subtitle": "PGS",
    "dvd_subtitle": "VobSub", "dvb_subtitle": "DVB", "xsub": "XSUB",
    "dvb_teletext": "Teletext",
}
CHANNELS = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}


def language_name(code):
    code = (code or "").strip().lower()
    if code in _UNKNOWN_LANG:
        return "Unknown language"
    return LANGUAGES.get(code.split("-")[0], code.upper())


def iso3(code):
    """Three-letter language tag that the MP4 muxer accepts."""
    base = (code or "").strip().lower().split("-")[0]
    if base in ("en", "eng"):
        return "eng"
    if len(base) == 3 and base.isalpha() and base not in _UNKNOWN_LANG:
        return base
    return "und"


def _describe(stream, index, kind):
    tags = stream.get("tags") or {}
    lang = str(tags.get("language", "")).strip().lower().replace("_", "-")
    title = str(tags.get("title", "")).strip()
    low = title.lower()
    disp = stream.get("disposition") or {}
    codec = str(stream.get("codec_name", "unknown"))

    english = (lang in _EN_CODES or lang.startswith("en-")
               or bool(re.search(r"\benglish\b|\beng\b", low)))
    forced = bool(disp.get("forced")) or "forced" in low
    commentary = "commentary" in low or "comment" in low
    described = ("audio description" in low or "descriptive" in low
                 or "visually impaired" in low or bool(disp.get("visual_impaired")))
    sdh = bool(disp.get("hearing_impaired")) or "sdh" in low or "hearing" in low
    is_default = bool(disp.get("default"))

    parts = [language_name(lang)]
    usable = True
    if kind == "audio":
        name = AUDIO_CODECS.get(codec, codec.upper())
        if codec == "dts" and stream.get("profile"):
            name = str(stream["profile"])
        parts.append(name)
        channels = stream.get("channels")
        if channels:
            parts.append(CHANNELS.get(channels, "%s ch" % channels))
    else:
        parts.append(SUB_CODECS.get(codec, codec))
        if codec in IMAGE_SUB_CODECS and codec not in READABLE_PICTURES:
            usable = False
    if title:
        parts.append('"%s"' % title)
    if is_default:
        parts.append("default")
    if forced:
        parts.append("forced")
    if sdh:
        parts.append("SDH")
    if commentary:
        parts.append("commentary")
    if described:
        parts.append("audio description")
    if codec in IMAGE_SUB_CODECS:
        parts.append("pictures, read as text" if usable else "pictures, can't be read")
    return {
        "index": index, "label": "%d. %s" % (index + 1, " \u00b7 ".join(parts)),
        "lang": lang, "title": title, "codec": codec, "english": english,
        "default": is_default, "forced": forced, "commentary": commentary,
        "described": described, "sdh": sdh, "usable": usable,
        "picture": kind != "audio" and codec in IMAGE_SUB_CODECS,
    }


def list_tracks(streams):
    """Return (audio_tracks, subtitle_tracks); each is a list of dicts with a zero-based
    'index' within its own type and a human-readable 'label'."""
    audio, subs = [], []
    for stream in streams:
        kind = stream.get("codec_type")
        if kind == "audio":
            audio.append(_describe(stream, len(audio), "audio"))
        elif kind == "subtitle":
            subs.append(_describe(stream, len(subs), "subtitle"))
    return audio, subs


def suggest_audio(audio):
    """Best starting guess: English, not commentary, marked default. Return its index."""
    if not audio:
        return None
    best = min(audio, key=lambda t: (not t["english"], t["commentary"] or t["described"],
                                     not t["default"], t["index"]))
    return best["index"]


def suggest_subtitle(subs):
    """Best starting guess among readable text tracks: English, full (not forced-only)."""
    usable = [t for t in subs if t["usable"]]
    if not usable:
        return None
    best = min(usable, key=lambda t: (not t["english"], t["forced"], t["picture"], t["commentary"],
                                      t["sdh"], not t["default"], t["index"]))
    return best["index"]


# --------------------------------------------------------------------------
# Subtitles
# --------------------------------------------------------------------------
def english_track(subs):
    """The best English subtitle track inside the movie (text before pictures), or None."""
    usable = [t for t in subs if t["usable"] and t["english"]]
    if not usable:
        return None
    return min(usable, key=lambda t: (t["forced"], t["picture"], t["commentary"], t["sdh"],
                                      not t["default"], t["index"]))["index"]


def extract_srt(video, sub_index, dest):
    run(["ffmpeg", "-y", "-v", "error", "-i", video,
         "-map", "0:s:%d" % sub_index, "-c:s", "srt", dest])


# --------------------------------------------------------------------------
# Picture subtitles (Blu-ray PGS and DVD VobSub)
# The pictures are copied out with ffmpeg, unpacked here, and the words in each one are
# read with Apple's built-in text recognition (the small cleancut-ocr helper).
# --------------------------------------------------------------------------
READABLE_PICTURES = {"hdmv_pgs_subtitle", "dvd_subtitle"}
OCR_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cleancut_ocr.swift")


def find_ocr_helper():
    """The picture reader: shipped inside the app, or built once from cleancut_ocr.swift.
    On Windows it's Windows' own text recognition (cleancut_ocr_win.py). Returns a command."""
    if os.name == "nt":
        if getattr(sys, "frozen", False):
            return [sys.executable, "--ocr"]
        base = os.path.dirname(os.path.abspath(__file__))
        for p in (os.path.join(base, "cleancut_ocr_win.py"), os.path.join(base, "windows", "cleancut_ocr_win.py")):
            if os.path.isfile(p):
                return [sys.executable, p]
        raise RuntimeError("The picture-subtitle reader is missing. Reinstall Clean Cut.")
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cleancut-ocr")
    if os.access(here, os.X_OK):
        return [here]
    built = os.path.join(CLEANCUT_HOME, "cleancut-ocr")
    if os.access(built, os.X_OK) and (not os.path.isfile(OCR_SOURCE)
                                      or os.path.getmtime(built) >= os.path.getmtime(OCR_SOURCE)):
        return [built]
    if os.path.isfile(OCR_SOURCE) and shutil.which("swiftc"):
        os.makedirs(CLEANCUT_HOME, exist_ok=True)
        run(["swiftc", "-O", OCR_SOURCE, "-o", built])
        return [built]
    raise RuntimeError("The picture-subtitle reader is missing. Download Clean Cut again.")


def _packets(data, crc_text):
    """ffmpeg's framecrc list (time and size of each packet) + the raw bytes -> packets."""
    tb, out, at = 1 / 1000, [], 0
    for line in crc_text.splitlines():
        m = re.match(r"#tb 0: (\d+)/(\d+)", line)
        if m:
            tb = int(m.group(1)) / int(m.group(2))
            continue
        if not line or line.startswith("#"):
            continue
        p = [x.strip() for x in line.split(",")]
        if len(p) < 5:
            continue
        pts, dur, size = int(p[2]), int(p[3]), int(p[4])
        out.append((pts * tb, dur * tb if 0 < dur < 4e9 else 0, data[at:at + size]))
        at += size
    return out


def _pgs_segments(d):
    i = 0
    while i + 3 <= len(d):
        if d[i:i + 2] == b"PG" and i + 13 <= len(d):
            i += 10
        typ, ln = d[i], (d[i + 1] << 8) | d[i + 2]
        if i + 3 + ln > len(d):
            break
        yield typ, d[i + 3:i + 3 + ln]
        i += 3 + ln


def _pgs_draw(data, w, h, out, ow, ox, oy, lum):
    i = x = y = 0
    n_data = len(data)
    while i < n_data and y < h:
        b = data[i]; i += 1
        if b:
            c, n = b, 1
        else:
            b2 = data[i]; i += 1
            if b2 == 0:
                x, y = 0, y + 1
                continue
            n = b2 & 0x3F
            if b2 & 0x40:
                n = (n << 8) | data[i]; i += 1
            c = 0
            if b2 & 0x80:
                c = data[i]; i += 1
        v = lum[c]
        if v != 255 and x < w:
            k = min(n, w - x)
            row = (oy + y) * ow + ox + x
            out[row:row + k] = bytes([v]) * k
        x += n


def _pgs_events(packets):
    palettes, objects, events = {}, {}, []
    pcs = opened = None
    for t, _, d in packets:
        for typ, s in _pgs_segments(d):
            if typ == 0x14:
                pal = palettes.setdefault(s[0], {})
                for i in range(2, len(s) - 4, 5):
                    pal[s[i]] = (s[i + 1], s[i + 4])
            elif typ == 0x15:
                oid = (s[0] << 8) | s[1]
                if s[3] & 0x80:
                    objects[oid] = {"w": (s[7] << 8) | s[8], "h": (s[9] << 8) | s[10], "parts": [s[11:]]}
                elif oid in objects:
                    objects[oid]["parts"].append(s[4:])
            elif typ == 0x16:
                n, lst, i = s[10], [], 11
                for _ in range(n):
                    if i + 8 > len(s):
                        break
                    lst.append(((s[i] << 8) | s[i + 1], (s[i + 4] << 8) | s[i + 5], (s[i + 6] << 8) | s[i + 7]))
                    i += 16 if s[i + 3] & 0x80 else 8
                pcs = (s[9], lst, t)
            elif typ == 0x80 and pcs:
                if opened:
                    opened["end"] = pcs[2]
                    opened = None
                pal_id, lst, start = pcs
                pal = palettes.get(pal_id)
                objs = [(x, y, objects[o]) for o, x, y in lst if o in objects]
                if pal and objs:
                    lum = bytearray(b"\xff" * 256)
                    for k, (yy, a) in pal.items():
                        lum[k] = 255 - round(max(0, min(255, (yy - 16) * 255 / 219)) * a / 255)
                    opened = {"start": start, "end": 0, "kind": "pgs", "lum": bytes(lum),
                              "objs": [(x, y, o["w"], o["h"], b"".join(o["parts"])) for x, y, o in objs]}
                    events.append(opened)
                pcs = None
    if opened:
        opened["end"] = opened["start"] + 4
    return [e for e in events if e["end"] > e["start"]]


def _dvd_palette(header):
    m = re.search(rb"palette:\s*([0-9a-fA-F]{6}(?:\s*,\s*[0-9a-fA-F]{6}){15})", header or b"")
    if not m:
        return None
    out = []
    for h in m.group(1).split(b","):
        v = int(h.strip(), 16)
        out.append(0.299 * (v >> 16) + 0.587 * (v >> 8 & 255) + 0.114 * (v & 255))
    return out


def _dvd_events(packets, palette):
    events = []
    for t, dur, d in packets:
        if len(d) < 4:
            continue
        size, ctrl = (d[0] << 8) | d[1], (d[2] << 8) | d[3]
        if size > len(d) or ctrl >= size:
            continue
        colors, alpha = [0, 1, 2, 3], [0, 15, 15, 15]
        x1 = y1 = 0
        x2 = y2 = -1
        off1 = off2 = 4
        on = off = None
        at, guard = ctrl, 0
        while at + 4 <= size and guard < 64:
            guard += 1
            raw, nxt = (d[at] << 8) | d[at + 1], (d[at + 2] << 8) | d[at + 3]
            delay = None if raw == 0xFFFF else raw * 1024 / 90000
            i = at + 4
            while i < size:
                cmd = d[i]; i += 1
                if cmd in (0, 1):
                    if on is None:
                        on = delay or 0
                elif cmd == 2:
                    if delay is not None:
                        off = delay
                elif cmd == 3:
                    colors = [d[i + 1] & 15, d[i + 1] >> 4, d[i] & 15, d[i] >> 4]; i += 2
                elif cmd == 4:
                    alpha = [d[i + 1] & 15, d[i + 1] >> 4, d[i] & 15, d[i] >> 4]; i += 2
                elif cmd == 5:
                    x1 = (d[i] << 4) | (d[i + 1] >> 4); x2 = ((d[i + 1] & 15) << 8) | d[i + 2]
                    y1 = (d[i + 3] << 4) | (d[i + 4] >> 4); y2 = ((d[i + 4] & 15) << 8) | d[i + 5]; i += 6
                elif cmd == 6:
                    off1 = (d[i] << 8) | d[i + 1]; off2 = (d[i + 2] << 8) | d[i + 3]; i += 4
                else:
                    break
            if nxt == at or nxt >= size:
                break
            at = nxt
        w, h = x2 - x1 + 1, y2 - y1 + 1
        if w <= 0 or h <= 0 or on is None:
            continue
        lum = bytes(255 - round((palette[colors[k]] if palette else (0, 255, 0, 128)[k]) * alpha[k] / 15)
                    for k in range(4))
        end = t + off if off is not None and off > on else t + dur if dur else 0
        events.append({"start": t + on, "end": end, "kind": "dvd", "lum": lum, "w": w, "h": h,
                       "data": d, "offs": (off1, off2), "ctrl": ctrl, "guessed": not end})
    for k, e in enumerate(events):
        if not e["end"]:
            e["end"] = min(events[k + 1]["start"], e["start"] + 6) if k + 1 < len(events) else e["start"] + 4
    return [e for e in events if e["end"] > e["start"]]


def _dvd_draw(e, out):
    d, w, h, lum, limit = e["data"], e["w"], e["h"], e["lum"], e["ctrl"]
    pos = [e["offs"][0] * 2, e["offs"][1] * 2]
    for y in range(h):
        f = y & 1
        x = 0

        def nib():
            p = pos[f]; pos[f] += 1
            b = d[p >> 1]
            return b & 15 if p & 1 else b >> 4
        while x < w and (pos[f] >> 1) < limit:
            v = nib()
            if v < 0x4:
                v = (v << 4) | nib()
                if v < 0x10:
                    v = (v << 4) | nib()
                    if v < 0x40:
                        v = (v << 4) | nib()
            n, c = v >> 2, v & 3
            if n == 0:
                n = w - x
            val = lum[c]
            if val != 255:
                k = min(n, w - x)
                out[y * w + x:y * w + x + k] = bytes([val]) * k
            x += n
        if pos[f] & 1:
            pos[f] += 1


def _paint(e, margin=16):
    """Black letters on white, trimmed to the words. Returns (w, h, bytes) or None."""
    if e["kind"] == "pgs":
        x0 = min(o[0] for o in e["objs"]); y0 = min(o[1] for o in e["objs"])
        w = max(o[0] + o[2] for o in e["objs"]) - x0; h = max(o[1] + o[3] for o in e["objs"]) - y0
        raw = bytearray(b"\xff" * (w * h))
        for x, y, ow, oh, data in e["objs"]:
            _pgs_draw(data, ow, oh, raw, w, x - x0, y - y0, e["lum"])
    else:
        w, h = e["w"], e["h"]
        raw = bytearray(b"\xff" * (w * h))
        _dvd_draw(e, raw)
    rows = [y for y in range(h) if min(raw[y * w:(y + 1) * w]) < 160]
    if not rows:
        return None
    cols = [x for x in range(w) if min(raw[x::w]) < 160]
    ya, yb, xa, xb = rows[0], rows[-1], cols[0], cols[-1]
    cw, ch = xb - xa + 1 + 2 * margin, yb - ya + 1 + 2 * margin
    img = bytearray(b"\xff" * (cw * ch))
    for y in range(ya, yb + 1):
        img[(y - ya + margin) * cw + margin:(y - ya + margin) * cw + margin + xb - xa + 1] = raw[y * w + xa:y * w + xb + 1]
    if e["kind"] == "dvd":   # small DVD letters read better drawn twice as big
        big = bytearray()
        for y in range(ch):
            row = bytes(b for b in img[y * cw:(y + 1) * cw] for _ in (0, 1))
            big += row + row
        img, cw, ch = big, cw * 2, ch * 2
    return cw, ch, bytes(img)


def _write_png(path, w, h, gray):
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    rows = b"".join(b"\0" + gray[y * w:(y + 1) * w] for y in range(h))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def tidy_ocr(text):
    """Common misreads in subtitle text."""
    out = []
    for line in text.split("\n"):
        line = line.replace("|", "I")
        line = re.sub(r"([a-z,]\s+)Is\b", r"\1is", line)
        line = re.sub(r"\bl(?=['’](?:m|ll|d|ve)\b)", "I", line)
        line = re.sub(r"(^|[\s\"“-])l(?=\s|$|[,.!?])", r"\1I", line)
        line = re.sub(r"(\b[a-z]+\s)1(?=[?!.,]|$)", r"\1I", line)
        line = re.sub(r"(\w)\s+([?!,;:])", r"\1\2", line)
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            out.append(line)
    return "\n".join(out)


def read_picture_subs(video, sub_index, codec, dest, progress=None):
    """Copy out a picture subtitle track, read the words in every picture and write an .srt.
    progress(text) is told how far along it is. Returns the number of lines."""
    helper = find_ocr_helper()
    with tempfile.TemporaryDirectory() as tmp:
        if progress:
            progress("Copying out the picture subtitles")
        bin_, crc, mkv = (os.path.join(tmp, n) for n in ("pics.bin", "pics.crc", "pics.mkv"))
        m = ["-map", "0:s:%d" % sub_index, "-c", "copy"]
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", video] + m + ["-f", "data", bin_] + m + ["-f", "framecrc", crc]
        dvd = codec == "dvd_subtitle"
        if dvd:
            cmd += m + ["-f", "matroska", mkv]
        run(cmd)
        with open(bin_, "rb") as f:
            data = f.read()
        with open(crc, encoding="utf-8", errors="replace") as f:
            packets = _packets(data, f.read())
        if dvd:
            with open(mkv, "rb") as f:
                events = _dvd_events(packets, _dvd_palette(f.read(65536)))
        else:
            events = _pgs_events(packets)
        if not events:
            raise RuntimeError("This subtitle track has no pictures in it.")
        # Same picture shown again (common on Blu-ray): read it once.
        keys, unique = {}, []
        for e in events:
            k = hashlib.sha1(e["lum"] + b"".join(o[4] for o in e["objs"]) if e["kind"] == "pgs"
                             else e["lum"] + e["data"][4:e["ctrl"]]).hexdigest()
            e["key"] = k
            if k not in keys:
                keys[k] = len(unique)
                unique.append(e)
        if progress:
            progress("Unpacking %d pictures" % len(unique))
        files = []
        for n, e in enumerate(unique):
            if progress and n % 50 == 0:
                progress("Unpacking the pictures: %d of %d" % (n, len(unique)))
            im = _paint(e)
            if im:
                p = os.path.join(tmp, "%05d.png" % n)
                _write_png(p, *im)
                files.append((n, p))
        texts = [""] * len(unique)
        cbk = getattr(_WATCH, "callback", None)
        try:
            proc = subprocess.Popen(helper, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                    start_new_session=True)
        except OSError as exc:
            raise RuntimeError("The picture-subtitle reader couldn't start on this computer (%s). "
                               "Use a subtitle file or make subtitles from the audio instead." % exc)
        if cbk:
            cbk(proc)
        try:
            proc.stdin.write("".join(p + "\n" for _, p in files))
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                texts[files[r["i"]][0]] = tidy_ocr(r.get("text", ""))
                if progress:
                    progress("Reading the words in the picture subtitles: %d of %d" % (r.get("done", 0), len(files)))
            err = proc.stderr.read()
            if proc.wait() != 0:
                raise RuntimeError("The picture-subtitle reader stopped: " + err.strip()[-300:])
        finally:
            if cbk:
                cbk(None)
    cues = []
    for e in events:
        text = texts[keys[e["key"]]]
        if not text:
            continue
        end = e["end"]
        if e.get("guessed"):
            end = min(end, e["start"] + max(1.5, min(6, 0.8 + len(text) * 0.065)))
        if cues and cues[-1][2] == text and e["start"] - cues[-1][1] < 0.25:
            cues[-1][1] = max(cues[-1][1], end)
        else:
            cues.append([e["start"], end, text])
    if not cues:
        raise RuntimeError("No words could be read in these picture subtitles.")
    write_srt(cues, dest)
    return len(cues)


# --------------------------------------------------------------------------
# Making subtitles from the audio (for movies with no text subtitles)
# Uses whisper.cpp (brew install whisper-cpp), which runs on this Mac. Two speech models
# listen: Whisper large-v3-turbo does the main pass (it hears far more words), and the
# smaller Whisper small.en listens again as a backup, so a swear word either one hears is
# caught. The models are downloaded once (about 1.1 GB together) and kept in Clean Cut's folder.
# --------------------------------------------------------------------------
IS_WIN = os.name == "nt"
CLEANCUT_HOME = os.path.expanduser(os.environ.get("MOVIE_MUTER_HOME") or (
    os.path.join(os.environ.get("LOCALAPPDATA") or "~", "CleanCut") if IS_WIN
    else "~/Library/Application Support/CleanCut"))
WHISPER_MODEL = "ggml-large-v3-turbo-q5_0.bin"    # main pass (about 570 MB)
BACKUP_MODEL = "ggml-small.en.bin"                 # backup pass (about 490 MB)
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
LISTEN_RECIPE = "turbo+small+small-3"
SHIFT = 15.0   # the third listen hears the movie 15 s later, so its 30-second chunks fall differently   # change when the listening changes, so movies are heard again
# The big model sometimes tidies up swearing (leaves it out or softens it), and in loud scenes
# any single listen can miss a shouted word. So the small model, which writes swearing down
# as it is, listens twice more: once to the movie's own sound, and once to the cleaned-up
# dialogue with a hint that this is uncensored dialogue (the hint makes the big model invent
# swear lines, but not the small one). A swear word any of the three hears is caught.
LISTEN_PROMPT = ("Uncensored movie dialogue, transcribed word for word, including swearing: "
                 "fuck, shit, damn, hell, ass, bitch, goddamn.")
WHISPER_MISSING = ("Making subtitles needs whisper.cpp. Reinstall Clean Cut." if IS_WIN else
                   "Making subtitles needs whisper.cpp. Open Terminal and run:  brew install whisper-cpp")


def find_whisper():
    for p in (shutil.which("whisper-cli"), "/opt/homebrew/bin/whisper-cli", "/usr/local/bin/whisper-cli"):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def _movie_key(video):
    st = os.stat(video)
    return hashlib.sha1(("%s|%d|%d" % (os.path.abspath(video), st.st_size, int(st.st_mtime))).encode()).hexdigest()[:16]


def generated_srt_path(video):
    """Where subtitles made for this movie are kept, so they're only made once
    (made again if the way Clean Cut listens has changed since)."""
    key = hashlib.sha1((_movie_key(video) + "|" + LISTEN_RECIPE).encode()).hexdigest()[:16]
    return os.path.join(CLEANCUT_HOME, "generated_subs", key + ".srt")


def ensure_whisper_model(progress=None, name=WHISPER_MODEL, span=(0.0, 100.0)):
    """Download a speech model once. progress("download", percent) covers span of the total."""
    folder = os.path.join(CLEANCUT_HOME, "models")
    path = os.path.join(folder, name)
    if os.path.isfile(path) and os.path.getsize(path) > 100 * 1024 * 1024:
        return path
    os.makedirs(folder, exist_ok=True)
    part = path + ".part"
    req = urllib.request.Request(MODEL_URL + name, headers={"User-Agent": "CleanCut"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            total, got = int(r.headers.get("Content-Length") or 0), 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if progress and total:
                    progress("download", span[0] + (span[1] - span[0]) * got / total)
    except Exception as exc:
        try:
            os.remove(part)
        except OSError:
            pass
        raise RuntimeError("Couldn't download the speech model. Check your internet connection "
                           "and try again. (%s)" % exc)
    os.replace(part, path)
    return path


def _speech_filter(video, audio_index):
    """Make the dialogue easier to hear: on 5.1/7.1 sound use mostly the centre channel
    (where film dialogue lives), keep the speech frequencies, and even out the volume so quiet
    lines aren't lost next to loud music and explosions."""
    mix = ""
    try:
        info = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "a:%d" % audio_index,
                               "-show_entries", "stream=channel_layout,channels", "-of", "json",
                               video]).stdout)["streams"][0]
        layout = info.get("channel_layout") or ""
        if info.get("channels", 2) >= 3 and ("5.1" in layout or "7.1" in layout or "6.1" in layout):
            mix = "pan=mono|c0=0.8*FC+0.1*FL+0.1*FR,"
    except Exception:
        pass
    return mix + "highpass=f=80,lowpass=f=8000,dynaudnorm=f=150:g=15:p=0.9:m=20"


def _listen(whisper, model, wav, base, extra, progress, span, on_proc):
    cmd = [whisper, "-m", model, "-f", wav, "-l", "en", "-osrt", "-of", base,
           "-ml", "42", "-sow", "-pp"] + extra
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, errors="replace",
                            start_new_session=True)
    if on_proc:
        on_proc(proc)
    tail = []
    for line in proc.stderr:
        m = re.search(r"progress\s*=\s*(\d+)%", line)
        if m:
            if progress:
                progress("transcribe", span[0] + (span[1] - span[0]) * float(m.group(1)) / 100)
        elif line.strip():
            tail = (tail + [line.strip()])[-6:]
    if proc.wait() != 0 or not os.path.isfile(base + ".srt"):
        raise RuntimeError("whisper.cpp couldn't make subtitles:\n" + "\n".join(tail))
    return parse_srt(base + ".srt")


def combine_listens(main, backups, pattern):
    """The main transcript, plus any line from a backup where it heard a swear word that the
    main one has nothing for at that moment (the big model sometimes drops or misplaces one).
    Where the big model got stuck repeating one line (it does in loud scenes), that stretch is
    filled from the first backup instead. Returns (cues, number of lines added)."""
    cues = []   # [start, end, text, times repeated]
    for a, b, text in main:
        text = text.strip()
        if not text:
            continue
        if cues and cues[-1][2] == text and a - cues[-1][1] < 1.5:
            cues[-1][1] = max(cues[-1][1], b)
            cues[-1][3] += 1
            continue
        cues.append([a, b, text, 1])
    stuck = [(c[0], c[1]) for c in cues if c[3] >= 3]
    cues = [c for c in cues if c[3] < 3]
    added = 0
    if stuck and backups:
        for a, b, text in backups[0]:
            if text.strip() and any(sa - 0.5 < a and b < sb + 0.5 for sa, sb in stuck):
                cues.append([a, b, text.strip(), 1])
                added += 1
    hits = [(c[0], c[1]) for c in cues if pattern.search(c[2])]
    for a, b, text in (c for backup in backups for c in backup):
        text = text.strip()
        if not text or not pattern.search(text):
            continue
        if any(ha < b + 2.0 and hb > a - 2.0 for ha, hb in hits):
            continue
        cues.append([a, b, text, 1])
        hits.append((a, b))
        added += 1
    cues.sort(key=lambda c: (c[0], c[1]))
    return [(c[0], c[1], c[2]) for c in cues], added


def generate_srt(video, audio_index, dest, progress=None, on_proc=None):
    """Listen to one audio track and write English subtitles to dest (an .srt file).
    progress(step, percent) is called with step "download", "audio" or "transcribe".
    on_proc(process) receives each whisper process so it can be stopped."""
    whisper = find_whisper()
    if not whisper:
        raise RuntimeError(WHISPER_MISSING)
    model = ensure_whisper_model(progress, WHISPER_MODEL, (0.0, 54.0))
    backup = ensure_whisper_model(progress, BACKUP_MODEL, (54.0, 100.0))
    with tempfile.TemporaryDirectory() as tmp:
        plain, clear = os.path.join(tmp, "audio.wav"), os.path.join(tmp, "clear.wav")
        shifted = os.path.join(tmp, "shifted.wav")
        if progress:
            progress("audio", 0.0)
        src = ["ffmpeg", "-y", "-v", "error", "-i", video, "-map", "0:a:%d" % audio_index]
        out = ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"]
        speech = _speech_filter(video, audio_index)
        run(src + out + [plain] + ["-map", "0:a:%d" % audio_index, "-af", speech] + out + [clear]
            + ["-map", "0:a:%d" % audio_index, "-af", speech + ",adelay=%d:all=1" % (SHIFT * 1000)]
            + out + [shifted])
        # -mc 0: each 30-second chunk is heard fresh. Otherwise the big model can get stuck
        # repeating one line for minutes in loud scenes and lose the real dialogue.
        main = _listen(whisper, model, clear, os.path.join(tmp, "main"), ["-mc", "0"],
                       progress, (0.0, 60.0), on_proc)
        second = _listen(whisper, backup, plain, os.path.join(tmp, "backup"), [],
                         progress, (60.0, 80.0), on_proc)
        third = _listen(whisper, backup, shifted, os.path.join(tmp, "backup2"), ["--prompt", LISTEN_PROMPT],
                        progress, (80.0, 100.0), on_proc)
        third = [(max(0.0, a - SHIFT), b - SHIFT, t) for a, b, t in third if b > SHIFT + 0.05]
    try:
        pattern = build_pattern(settings=dict(load_settings(), words={}, extra_words=[]))
    except Exception:
        pattern = build_pattern()
    cues, _ = combine_listens(main, [second, third], pattern)
    if os.environ.get("CLEANCUT_KEEP_LISTENS"):   # for testing: keep both transcripts
        write_srt(main, dest + ".main.srt")
        write_srt(second, dest + ".backup.srt")
        write_srt(third, dest + ".backup2.srt")
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    write_srt(cues, dest)
    return dest


# --------------------------------------------------------------------------
# Subtitle files next to the movie (second choice)
# See find_sidecar_subs for the names it looks for (.srt, .vtt, .ass and .ssa work). The file is checked against the movie's sound and lined
# up if it's early, late, or made for a copy at a different frame rate.
# --------------------------------------------------------------------------
SIDECAR_EXTS = (".srt", ".vtt", ".ass", ".ssa")
SIDECAR_TAGS = ("", ".en", ".eng", ".english")


def folder_srt_path(video):
    """Where the lined-up copy of a subtitle file from the movie's folder is kept."""
    return os.path.join(CLEANCUT_HOME, "folder_subs", _movie_key(video) + ".srt")


def find_sidecar_subs(video):
    """English subtitle files that belong to this movie, best first:
    1. named like the movie: Movie.srt, Movie.en.srt, Movie.English.srt, Movie.eng.sdh.srt ...
    2. starting with the movie's name: Movie.1080p.YIFY.srt ...
    3. in a Subs or Subtitles folder next to it: Subs/English.srt, Subs/Movie/2_English.srt ...
    4. the only subtitle file in a folder that holds only this one movie.
    Forced (foreign-parts-only) and non-English files are skipped."""
    folder = os.path.dirname(os.path.abspath(video))
    stem = os.path.splitext(os.path.basename(video))[0].lower()
    lang_ok = {"", "en", "eng", "english", "sdh", "hi", "cc", "full", "default"}
    other_lang = re.compile(r"(?:^|[ ._\-\[\(])(?:fr|fre|fra|french|es|spa|spanish|de|ger|deu|german|it|ita|"
                            r"italian|pt|por|portuguese|nl|dut|dutch|ru|rus|russian|ar|ara|arabic|zh|chi|"
                            r"chinese|ja|jpn|japanese|ko|kor|korean|forced)(?:$|[ ._\-\]\)])", re.I)
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    subs = [n for n in names if n.lower().endswith(SIDECAR_EXTS) and not n.startswith(".")]
    ranked = []
    for n in subs:
        low = os.path.splitext(n)[0].lower()
        if low == stem:
            ranked.append((0, n))
        elif low.startswith(stem + "."):
            tags = set(low[len(stem) + 1:].split("."))
            if tags <= lang_ok:
                ranked.append((1, n))
            elif not other_lang.search(low[len(stem):]):
                ranked.append((2, n))
        elif low.startswith(stem) and not other_lang.search(low[len(stem):]):
            ranked.append((2, n))
    found = [os.path.join(folder, n) for _, n in sorted(ranked)]
    # Subs / Subtitles folders (how many downloaded movies come)
    for sub_dir in names:
        path = os.path.join(folder, sub_dir)
        if sub_dir.lower() not in ("subs", "sub", "subtitles", "subtitle") or not os.path.isdir(path):
            continue
        cands = []
        for root, _, files in os.walk(path):
            for n in files:
                low = n.lower()
                if low.endswith(SIDECAR_EXTS) and re.search(r"(?:^|[^a-z])(?:en|eng|english)(?:[^a-z]|$)", low) \
                        and "forced" not in low:
                    cands.append(os.path.join(root, n))
        # the biggest English file is usually the full one (SDH, or the most complete)
        found += sorted(cands, key=lambda p: -os.path.getsize(p))
    if not found and len(subs) == 1:
        videos = [n for n in names if n.lower().endswith((".mp4", ".mkv", ".m4v", ".mov", ".avi"))
                  and ".clean" not in n.lower() and "(cleaned)" not in n.lower()]
        if len(videos) == 1 and not other_lang.search(subs[0]):
            found.append(os.path.join(folder, subs[0]))
    return found


def _read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


# ---- lining subtitles up with the movie's sound --------------------------
SYNC_STEP = 0.1                     # seconds per frame
SYNC_RANGE = 90.0                   # look this far either way for the right offset
SYNC_RATES = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)


def speech_frames(video, audio_index):
    """Bitmask (one bit per 0.1 s) of the moments the voice band is louder than usual."""
    proc = run(
        ["ffmpeg", "-v", "error", "-i", video, "-map", "0:a:%d" % audio_index, "-vn", "-ac", "1",
         "-af", "aresample=16000,highpass=f=250,lowpass=f=3500,asetnsamples=n=1600:p=0,"
         "astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
         "-f", "null", "-"])
    levels = []
    for line in proc.stdout.splitlines():
        if line.startswith("lavfi.astats.Overall.RMS_level="):
            v = line.split("=", 1)[1]
            levels.append(-120.0 if v in ("-inf", "inf", "nan") else float(v))
    if not levels:
        raise RuntimeError("Couldn't read the movie's sound.")
    cut = sorted(levels)[int(len(levels) * 0.5)]
    mask = 0
    for i, v in enumerate(levels):
        if v > cut:
            mask |= 1 << i
    return mask, len(levels)


def _cue_mask(cues, rate, frames):
    mask = 0
    for a, b, text in cues:
        if not _spoken(text).strip():
            continue
        i, j = int(a * rate / SYNC_STEP), int(b * rate / SYNC_STEP)
        if j > i:
            mask |= ((1 << (j - i)) - 1) << max(i, 0)
    return mask & ((1 << frames) - 1) if frames else mask


def _popcount(n):
    return n.bit_count() if hasattr(n, "bit_count") else bin(n).count("1")


def _best_shift(speech, cue_mask, frames, limit):
    """Try every shift. Returns (best shift in frames, how far above normal it stands,
    share of subtitle time that lands on speech at the best shift, the same share at the
    best shift at least 3 seconds away from it)."""
    full = (1 << frames) - 1
    total = _popcount(cue_mask) or 1
    scores = []
    for s in range(-limit, limit + 1):
        shifted = (cue_mask << s if s >= 0 else cue_mask >> -s) & full
        scores.append((_popcount(shifted & speech), s))
    vals = [v for v, _ in scores]
    mean = sum(vals) / len(vals)
    sd = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5 or 1.0
    best, shift = max(scores)
    far = max([v for v, s in scores if abs(s - shift) * SYNC_STEP >= 3.0] or [0])
    return shift, (best - mean) / sd, best / float(total), far / float(total)


def _fits(z, share, far_share):
    """Sure enough that the subtitles line up at this shift?"""
    return z >= 6.0 or (z >= 4.0 and share >= 0.7 and share - far_share >= 0.15)


def sync_cues(cues, speech, frames):
    """Find the rate and offset that line the subtitles up with the speech.
    Returns (rate, offset_seconds, confidence) or None if nothing fits well."""
    limit = min(int(SYNC_RANGE / SYNC_STEP), max(10, frames // 2))
    results = []
    for rate in SYNC_RATES:
        shift, z, share, far = _best_shift(speech, _cue_mask(cues, rate, frames), frames, limit)
        results.append((z, share, far, rate, shift))
    best = max(results)
    plain = [r for r in results if r[3] == 1.0][0]
    if plain[0] >= best[0] * 0.97 and _fits(*plain[:3]):
        best = plain   # no speed change is far more common; prefer it when it fits as well
    z, share, far, rate, shift = best
    if not _fits(z, share, far):
        return None
    # The two halves of the movie must agree, or this is a different cut of the film.
    half = frames // 2
    lo = (1 << half) - 1
    full = (1 << frames) - 1
    first = [c for c in cues if c[1] * rate < half * SYNC_STEP]
    second = [c for c in cues if c[0] * rate >= half * SYNC_STEP]
    if len(first) > 20 and len(second) > 20:
        m = _cue_mask(cues, rate, frames)
        s1 = _best_shift(speech & lo, m & lo, frames, limit)[0]
        s2 = _best_shift(speech & ~lo & full, m & ~lo & full, frames, limit)[0]
        if abs(s1 - s2) * SYNC_STEP > 1.0:
            return None
    return rate, shift * SYNC_STEP, z


def prepare_sidecar(src, video, audio_index, dest, progress=None):
    """Copy a subtitle file from the movie's folder to dest as clean UTF-8 SRT, lined up with
    the movie's sound when the check is sure. Returns (lines, seconds moved or None if the
    timing couldn't be confirmed)."""
    with tempfile.TemporaryDirectory() as tmp:
        srt = os.path.join(tmp, "in.srt")
        text = _read_text(src)
        if src.lower().endswith(".srt"):
            with open(srt, "w", encoding="utf-8") as f:
                f.write(text)
        else:
            utf8 = os.path.join(tmp, "in" + os.path.splitext(src)[1].lower())
            with open(utf8, "w", encoding="utf-8") as f:
                f.write(text)
            run(["ffmpeg", "-y", "-v", "error", "-i", utf8, "-c:s", "srt", srt])
        cues = parse_srt(srt)
    if not cues:
        raise RuntimeError("%s has no readable subtitle lines." % os.path.basename(src))
    moved = None
    if len(cues) >= 20:
        if progress:
            progress("listen", "Checking the subtitle file's timing against the movie")
        speech, frames = speech_frames(video, audio_index)
        fit = sync_cues(cues, speech, frames)
        if fit:
            rate, offset, _ = fit
            moved = 0.0 if rate == 1.0 and abs(offset) < 0.15 else offset
            if moved:
                cues = [(a * rate + offset, b * rate + offset, t) for a, b, t in cues]
                cues = [(max(0.0, a), b, t) for a, b, t in cues if b > 0]
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    write_srt(cues, dest)
    return len(cues), moved


# --------------------------------------------------------------------------
# Naming the cleaned movie: "<Movie Name> (cleaned).mkv"
# The name comes from the file name, checked against IMDb's title search so it's the
# movie's official name ("the.prestige.2006.1080p.mp4" -> "The Prestige").
# --------------------------------------------------------------------------
def guess_title(video):
    """Movie name and year from the file name, e.g. 'The.Prestige.2006.1080p.mp4'."""
    name = os.path.splitext(os.path.basename(video))[0]
    name = re.sub(r"\.clean$", "", name, flags=re.I)
    name = re.sub(r"[._]+", " ", name)
    year = None
    m = re.search(r"[\(\[ ]((?:19|20)\d\d)(?:[\)\] ]|$)", " " + name)
    if m:
        year = int(m.group(1))
        name = name[:max(0, m.start() - 1)]
    name = re.split(r"\b(?:1080p|2160p|720p|480p|4k|bluray|blu ray|brrip|bdrip|web ?dl|webrip|"
                    r"hdrip|dvdrip|x264|x265|h264|hevc|remux|extended|unrated)\b", name, flags=re.I)[0]
    return re.sub(r"[\s\-\[\(]+$", "", name).strip(), year


def official_title(video):
    import urllib.parse
    title, year = guess_title(video)
    if not title:
        return os.path.splitext(os.path.basename(video))[0]
    fallback = title if not title.islower() else title.title()

    def norm(t):
        t = t.lower().replace("&", "and").replace("'", "").replace("\u2019", "")
        return re.sub(r"[^a-z0-9]+", " ", t).strip()
    query = title + (" %d" % year if year else "")
    url = ("https://v3.sg.media-imdb.com/suggestion/x/%s.json"
           % urllib.parse.quote(query.lower().strip()))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "CleanCut"}),
                                    timeout=8) as r:
            results = json.loads(r.read().decode("utf-8")).get("d") or []
    except Exception:
        return fallback
    for item in results:
        name = item.get("l") or ""
        if item.get("qid") not in ("movie", "tvMovie", "video", "tvSpecial", "short"):
            continue
        if year and item.get("y") and abs(int(item["y"]) - year) > 1:
            continue
        a, b = norm(name), norm(title)
        if not a:
            continue
        # Same letters, ignoring capitals, spaces, punctuation and a leading "The"
        # ("spiderman into the spider verse" = "Spider-Man: Into the Spider-Verse").
        if re.sub(r"^the|\s", "", a) == re.sub(r"^the|\s", "", b):
            return name
    return fallback


def cleaned_output_path(video, title=None, ext="mkv"):
    title = title or official_title(video)
    safe = re.sub(r"\s*:\s*", " - ", title)
    safe = re.sub(r'[/\\?%*|"<>\x00-\x1f]', "", safe).strip(" .") or "Movie"
    return os.path.join(os.path.dirname(os.path.abspath(video)), safe + " (cleaned)." + ext)


def parse_srt(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        blocks = re.split(r"\n\s*\n", f.read().replace("\r\n", "\n").replace("\r", "\n"))
    cues = []
    for block in blocks:
        lines = block.strip().split("\n")
        for i, line in enumerate(lines):
            m = TIME_RE.search(line)
            if m:
                start = to_seconds(*m.group(1, 2, 3, 4))
                end = to_seconds(*m.group(5, 6, 7, 8))
                text = " ".join(l.strip() for l in lines[i + 1:]).strip()
                text = re.sub(r"<[^>]+>|\{[^}]*\}", "", text)  # strip tags / ASS overrides
                cues.append((start, end, text))
                break
    return cues


def _whole_word(words):
    escaped = sorted((re.escape(w) for w in words), key=len, reverse=True)
    return (r"\b(?:" + "|".join(escaped) + r")(?:s|ed|in'?|ing|er|ers)?\b")


# --------------------------------------------------------------------------
# Settings (the app's Settings page writes these; the command line reads them too)
# --------------------------------------------------------------------------
# What each word rule covers, for the Settings page. God, Jesus and Christ are set
# line by line after each scan (religious_lines).
# Shown starred in Settings, so the words aren't spelled out.
WORD_LABELS = [
    ("fuck", "f**k", "every form: motherf****r, f***ing ..."),
    ("shit", "sh*t", "bulls**t, sh***y ..."),
    ("cunt", "c**t", ""),
    ("bitch", "b***h", "b****y, sons of b*****s ..."),
    ("bastard", "b*****d", ""),
    ("whore", "wh**e", ""),
    ("slut", "sl*t", ""),
    ("slurs", "racial and gay slurs", ""),
    ("dick", "d**k", "d**khead ..."),
    ("cock", "c**k", "c**ks****r ..."),
    ("pussy", "p***y", ""),
    ("ass", "a**", "a**hole, jacka**, dumba** ..."),
    ("arse", "a**e", "a**ehole"),
    ("brit", "British swear words", "b*****ks, w****r, t****r, tw*t, pr*ck, b****r"),
    ("douche", "d****e", "d****ebag"),
    ("goddam", "godd**n", "godd**mit"),
    ("damn", "d**n", "d**ned, d**nit ..."),
    ("dammit", "d**mit", ""),
    ("hell", "h**l", "what the h**l ..."),
    ("piss", "p**s", "p**sed, p**sing ..."),
    ("sexual", "sexual words", "s*x, s*xy, h***y, p**n, b**bs, t*ts ..."),
    ("mild", "mild words", "fr**k, fr***ing, fr****ng, fr***ing, e**ing"),
    ("obscured", "already-starred spellings", "words the subtitles already starred out"),
]
DEFAULT_SETTINGS = {
    "words": {rule: "mute" for rule, _, _ in WORD_LABELS},   # rule -> "mute" or "allow"
    "dick_name": True,          # leave "Dick" (capital D) alone: it's a name
    "extra_words": [],          # more words to mute
    "whole_line": True,         # mute the whole subtitle line (False: just the word)
    "line_pad": LINE_PAD,       # extra seconds of silence around a muted line
    "format": "mkv",            # saved file: "mkv" or "mp4"
}


def settings_path():
    return os.path.join(CLEANCUT_HOME, "settings.json")


def clean_settings(data):
    """Defaults, overlaid with whatever valid values data has."""
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    if not isinstance(data, dict):
        return out
    for key, choices in (("words", ("mute", "allow")),):
        given = data.get(key)
        if isinstance(given, dict):
            for k, v in given.items():
                if k in out[key] and v in choices:
                    out[key][k] = v
    for key in ("dick_name", "whole_line"):
        if isinstance(data.get(key), bool):
            out[key] = data[key]
    words = data.get("extra_words")
    if isinstance(words, str):
        words = words.split(",")
    if isinstance(words, list):
        out["extra_words"] = sorted({str(w).strip().lower() for w in words if str(w).strip()})[:500]
    try:
        out["line_pad"] = min(2.0, max(0.0, round(float(data.get("line_pad", LINE_PAD)), 2)))
    except (TypeError, ValueError):
        pass
    if data.get("format") in ("mkv", "mp4"):
        out["format"] = data["format"]
    return out


def load_settings(path=None):
    try:
        with open(path or settings_path(), encoding="utf-8") as f:
            return clean_settings(json.load(f))
    except (OSError, ValueError):
        return clean_settings({})


def save_settings(data, path=None):
    data = clean_settings(data)
    path = path or settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)
    return data


def build_pattern(words=None, add=(), skip=(), settings=None):
    """words: custom list that REPLACES the built-in filter (from --words).
    add: extra words on top. skip: built-in rule names to switch off.
    settings: from load_settings() (read from disk if not given)."""
    settings = settings or load_settings()
    skip = set(skip) | {r for r, v in settings["words"].items() if v == "allow"}
    add = list(add) + settings["extra_words"]
    parts = []
    if words:
        parts.append(_whole_word(words))
    else:
        parts += [r for name, r in RULES.items() if name not in skip]
    if add:
        parts.append(_whole_word(add))
    if not parts:
        sys.exit("The filter is empty: nothing to mute.")
    compiled = re.compile("|".join("(?:%s)" % p for p in parts), re.IGNORECASE)
    return ProfanityFilter(compiled, settings["dick_name"] and "dick" not in skip)


def censor(text, pattern, keep_holy=False):
    """Replace each swear word with asterisks, keeping the rest of the line."""
    return pattern.sub("****", text, keep_holy)


# Things in a subtitle line that aren't spoken, so they shouldn't count toward timing.
_NON_SPEECH_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|[\u266a\u266b]+|^[A-Z][A-Z0-9 .'\-]{1,24}:\s*")


def _spoken(text):
    return re.sub(r"\s+", " ", _NON_SPEECH_RE.sub(" ", text)).strip()


def cue_hits(start, end, text, pattern, lead_pad=LEAD_PAD, tail_pad=TAIL_PAD,
             whole_line=WHOLE_LINE, line_pad=LINE_PAD, keep_holy=False):
    """Return (mute_start, mute_end, word) for the swear words in one subtitle line.

    whole_line (the default): silence the entire time the line is on screen, plus LINE_PAD
    on each side, and return one entry for the line. Otherwise the moment each word is
    spoken is estimated from where it sits in the line, then padded on both sides.
    """
    spoken = _spoken(text)
    matches = list(pattern.finditer(spoken, keep_holy))
    if not matches:   # e.g. the swear word was inside (parentheses): fall back to the raw text
        spoken = re.sub(r"\s+", " ", text).strip()
        matches = list(pattern.finditer(spoken, keep_holy))
    if not matches:
        return []
    if whole_line:
        words = ", ".join(m.group(0) for m in matches)
        return [(max(0.0, start - line_pad), end + line_pad, words)]
    total = max(1, len(spoken))
    length = max(0.1, end - start)
    lo, hi = max(0.0, start - CUE_SLACK), end + CUE_SLACK
    hits = []
    for m in matches:
        word_start = start + length * m.start() / total
        word_end = start + length * m.end() / total
        a = max(lo, word_start - lead_pad)
        b = min(hi, word_end + tail_pad)
        if b <= a:
            a, b = max(0.0, word_start - lead_pad), word_end + tail_pad
        hits.append((a, b, m.group(0)))
    return hits


def find_hits(cues, pattern, lead_pad=LEAD_PAD, tail_pad=TAIL_PAD, whole_line=WHOLE_LINE,
              line_pad=LINE_PAD, keep=()):
    """keep: what's kept in each line, from kept_lines."""
    hits = []
    for i, (start, end, text) in enumerate(cues):
        hits += cue_hits(start, end, text, pattern, lead_pad, tail_pad, whole_line, line_pad,
                         _kept_in(keep, i))
    return sorted(hits)


def fmt_ts(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    sec, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, sec, ms)


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, (a, b, text) in enumerate(cues, 1):
            f.write("%d\n%s --> %s\n%s\n\n" % (i, fmt_ts(a), fmt_ts(b), text))


def merge(intervals):
    merged = []
    for s, e in sorted(intervals):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?", help="input movie file")
    ap.add_argument("-o", "--output", help='output file (default: "<Movie Name> (cleaned).mkv" next to the movie)')
    ap.add_argument("--list-tracks", action="store_true",
                    help="show the audio and subtitle tracks in the file and exit")
    ap.add_argument("--audio-track", type=int, default=None,
                    help="audio track to clean (zero-based; default: best English track)")
    ap.add_argument("--subtitle-track", type=int, default=None,
                    help="subtitle track to read swear words from (zero-based; default: best English track)")
    ap.add_argument("--pad", type=float, default=None,
                    help="set the same padding before and after each muted word")
    ap.add_argument("--lead-pad", type=float, default=LEAD_PAD,
                    help="seconds to begin muting before each word's estimated time (default %.2f)" % LEAD_PAD)
    ap.add_argument("--tail-pad", type=float, default=TAIL_PAD,
                    help="seconds to keep muting after each word's estimated time (default %.2f)" % TAIL_PAD)
    ap.add_argument("--srt", help="read swear words from this subtitle file instead of a built-in track")
    ap.add_argument("--sub-file", metavar="FILE",
                    help="use this subtitle file (.srt, .vtt, .ass), lined up with the movie's sound")
    ap.add_argument("--keep-religious", metavar="FILE",
                    help="JSON list of [line number, line text] where God/Jesus/Christ are kept")
    ap.add_argument("--settings", metavar="FILE",
                    help="settings file to use (default: the one the app's Settings page saves)")
    ap.add_argument("--generate-subs", action="store_true",
                    help="make English subtitles from the audio (for movies with no text subtitles)")
    ap.add_argument("--word-only", action="store_true",
                    help="mute around each swear word's estimated time instead of the whole subtitle line")
    ap.add_argument("--words", help="text file of words to mute, one per line (REPLACES built-in filter)")
    ap.add_argument("--add-words", help="extra words to mute on top of the built-in filter, comma separated")
    ap.add_argument("--skip-words", help="built-in filter rules to switch off, comma separated. Rules: " + ", ".join(RULES))
    ap.add_argument("--reencode", action="store_true",
                    help="re-encode video to H.264 for max compatibility (slower)")
    ap.add_argument("--cut", metavar="TIMES", default="",
                    help="cut these stretches out of the movie, e.g. 12:30-13:05,1:02:03-1:02:40 (or a text file of them)")
    ap.add_argument("--dry-run", action="store_true",
                    help="list matches and exit without encoding")
    args = ap.parse_args()

    if not args.input:
            return
    if not args.input:
        ap.error("give a movie file")
    if not os.path.isfile(args.input):
        sys.exit("File not found: %s" % args.input)
    if args.pad is not None:
        if args.pad < 0:
            sys.exit("--pad must be zero or greater.")
        args.lead_pad = args.tail_pad = args.pad
    if args.lead_pad < 0 or args.tail_pad < 0:
        sys.exit("--lead-pad and --tail-pad must be zero or greater.")

    words_override = None
    if args.words:
        with open(args.words, encoding="utf-8") as f:
            words_override = [w.strip() for w in f if w.strip()]
    add = [w.strip() for w in (args.add_words or "").split(",") if w.strip()]
    skip = {w.strip().lower() for w in (args.skip_words or "").split(",") if w.strip()}
    unknown = skip - set(RULES)
    if unknown:
        sys.exit("Unknown --skip-words rule(s): %s\nValid rules: %s" % (", ".join(sorted(unknown)), ", ".join(RULES)))
    settings = load_settings(args.settings)
    pattern = build_pattern(words_override, add, skip, settings)

    say("STAGE: Inspecting movie streams")
    try:
        streams = probe(args.input)
    except subprocess.CalledProcessError as exc:
        sys.exit("Couldn't read that file: %s" % (exc.stderr or exc).__str__().strip()[-300:])
    audio, subs = list_tracks(streams)

    if args.list_tracks:
        say("Audio tracks:")
        for t in audio:
            say("  --audio-track %d     %s" % (t["index"], t["label"]))
        say("Subtitle tracks:")
        for t in subs:
            say("  --subtitle-track %d  %s" % (t["index"], t["label"]))
        return

    if not audio:
        sys.exit("No audio tracks found in this file.")
    audio_index = args.audio_track if args.audio_track is not None else suggest_audio(audio)
    if not 0 <= audio_index < len(audio):
        sys.exit("--audio-track must be between 0 and %d." % (len(audio) - 1))
    def show(step, pct):
        if step == "download" and int(pct) // 10 != show.last:
            show.last = int(pct) // 10
            say("Downloading the speech model (one time only): %d%%" % pct)
        elif step == "transcribe":
            say("Making subtitles: %d%%" % pct)
        elif step == "listen":
            say(pct)
    show.last = -1

    def from_folder(src):
        path = folder_srt_path(args.input)
        say("STAGE: Reading %s" % os.path.basename(src))
        n, moved = prepare_sidecar(src, args.input, audio_index, path, show)
        say("Using the subtitle file %s (%d lines; %s)." % (
            os.path.basename(src), n, "timing confirmed" if moved == 0 else
            "timing moved %+.1f s to fit this movie" % moved if moved else
            "timing couldn't be checked, used as is"))
        return path

    def make_from_audio():
        path = generated_srt_path(args.input)
        if not os.path.isfile(path):
            say("STAGE: Making subtitles from the audio")
            generate_srt(args.input, audio_index, path, show)
        return path

    english = english_track(subs)
    sub_index = None
    if args.srt:
        pass
    elif args.sub_file:
        try:
            args.srt = from_folder(args.sub_file)
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            sys.exit("Couldn't use %s: %s" % (args.sub_file, exc))
    elif args.generate_subs:
        try:
            args.srt = make_from_audio()
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            sys.exit(str(exc))
    elif args.subtitle_track is not None:
        sub_index = args.subtitle_track
        if not 0 <= sub_index < len(subs):
            sys.exit("--subtitle-track must be between 0 and %d." % (len(subs) - 1))
        if not subs[sub_index]["usable"]:
            sys.exit("Subtitle track %d is a kind of picture subtitle Clean Cut can't read. Pick another." % sub_index)
    else:
        # 1st: English text subtitles inside the movie. 2nd: a subtitle file next to the
        # movie. 3rd: make them from the audio.
        tried = []
        if english is not None:
            sub_index = english
        else:
            tried.append("Built in: " + ("this movie has no subtitles built in." if not subs else
                         "no English subtitles that can be read."))
            for src in find_sidecar_subs(args.input):
                try:
                    args.srt = from_folder(src)
                    break
                except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
                    tried.append("%s: %s" % (os.path.basename(src), exc))
            else:
                tried.append("Subtitle file: none next to the movie (name it like the movie, e.g. %s.srt)."
                             % os.path.splitext(os.path.basename(args.input))[0])
        if sub_index is None and not args.srt:
            if find_whisper():
                try:
                    args.srt = make_from_audio()
                except (RuntimeError, subprocess.CalledProcessError) as exc:
                    sys.exit("\n".join(tried + ["From the audio: %s" % exc]))
            else:
                sys.exit("\n".join(tried + ["From the audio: " + WHISPER_MISSING]))
    say("Using audio track %d: %s" % (audio_index, audio[audio_index]["label"]))
    if sub_index is None:
        say("Using subtitles from %s" % args.srt)
    else:
        say("Using subtitle track %d: %s" % (sub_index, subs[sub_index]["label"]))

    duration = media_duration(args.input)
    try:
        if os.path.isfile(args.cut):
            with open(args.cut, encoding="utf-8-sig", errors="replace") as f:
                args.cut = f.read()
        cuts = fit_cuts(parse_cuts(args.cut), duration)
    except ValueError as exc:
        sys.exit(str(exc))
    with tempfile.TemporaryDirectory() as tmp:
        say("STAGE: Reading the subtitle track")
        srt_in = args.srt or os.path.join(tmp, "chosen_subs.srt")
        try:
            if sub_index is not None and subs[sub_index]["picture"]:
                say("STAGE: Reading the words in the picture subtitles")
                read_picture_subs(args.input, sub_index, subs[sub_index]["codec"], srt_in, say)
            elif sub_index is not None:
                extract_srt(args.input, sub_index, srt_in)
            full_cues = parse_srt(srt_in)
        except subprocess.CalledProcessError as exc:
            sys.exit("Couldn't read subtitle track %d as text: %s" % (sub_index, (exc.stderr or "").strip()[-300:]))
        except (OSError, RuntimeError) as exc:
            sys.exit("Couldn't read the subtitles: %s" % exc)
        if not full_cues:
            sys.exit("The subtitles have no readable lines.")

        say("STAGE: Finding swear words")
        keep = {}
        if args.keep_religious:
            with open(args.keep_religious, encoding="utf-8") as f:
                keep = kept_lines(full_cues, json.load(f))
            say("Keeping words in %d line(s), as chosen." % len(keep))
        hits = find_hits(full_cues, pattern, args.lead_pad, args.tail_pad,
                         whole_line=settings["whole_line"] and not args.word_only,
                         line_pad=settings["line_pad"], keep=keep)
        say("%d subtitle lines scanned; %d mute event(s) prepared." % (len(full_cues), len(hits)))
        for start, end, token in hits:
            say("  %9.2f -> %9.2f  %s" % (start, end, token))

        if args.dry_run or not (hits or cuts):
            if not (hits or cuts):
                say("Nothing to mute. Squeaky clean already.")
            return

        intervals = merge([(start, end) for start, end, _ in hits])
        mute = ",".join(
            "volume=0:enable='between(t,%.3f,%.3f)'" % (start, end) for start, end in intervals
        )
        # Only real video tracks: rips often hide a logo or cover picture as a second "video"
        # track (an attached JPEG), which confuses players if it's copied over.
        videos = []
        for k, v in enumerate(s for s in streams if s.get("codec_type") == "video"):
            tags = {key.lower(): val for key, val in (v.get("tags") or {}).items()}
            if (v.get("disposition") or {}).get("attached_pic") or "filename" in tags or "mimetype" in tags \
                    or v.get("codec_name") in ("mjpeg", "png", "bmp", "gif"):
                continue
            videos.append((k, v))
        if cuts:
            videos = videos[:1]
            say("Cutting %d stretch(es), %.1f seconds." % (len(cuts), sum(b - a for a, b in cuts)))
            keeps, at = [], 0.0
            for a, b in cuts:
                if a - at > 0.05:
                    keeps.append((at, a))
                at = b
            if not duration or duration - at > 0.05:
                keeps.append((at, None))
            n = len(keeps)
            # Sound: muted first (in the original's time), then the kept pieces joined up.
            graph = "[0:a:%d]aresample=async=1:first_pts=0%s,asplit=%d%s;\n" % (
                audio_index, "," + mute if mute else "", n, "".join("[s%d]" % k for k in range(n)))
            for k, (a, b) in enumerate(keeps):
                graph += "[s%d]atrim=start=%.3f%s,asetpts=PTS-STARTPTS[p%d];\n" % (
                    k, a, ":end=%.3f" % b if b is not None else "", k)
            graph += "%sconcat=n=%d:v=0:a=1[a0]" % ("".join("[p%d]" % k for k in range(n)), n)
            for k, v in videos:
                gone = "+".join("gte(t,%.3f)*lt(t,%.3f)" % (a, b) for a, b in cuts)
                back = "".join("-gte(T,%.3f)*%.3f/TB" % (a, b - a) for a, b in cuts)
                graph += ";\n[0:v:%d]select='not(%s)',setpts='PTS%s'[v0]" % (k, gone, back)
        else:
            graph = "[0:a:%d]%s[a0]" % (audio_index, mute)
        graph_file = os.path.join(tmp, "filter.txt")
        with open(graph_file, "w", encoding="utf-8") as f:
            f.write(graph)

        say("STAGE: Preparing subtitle tracks")
        full_srt = os.path.join(tmp, "full_movie_clean_subs.srt")
        write_srt(cut_cues([(a, b, censor(text, pattern, keep.get(i, False)))
                            for i, (a, b, text) in enumerate(full_cues)], cuts), full_srt)

        # Safety track: ONLY the lines that contain a swear word, with the word starred out
        # and the rest of the line intact.
        safety_cues = []
        seen = set()
        for i, (a, b, text) in enumerate(full_cues):
            if not pattern.search(text, keep.get(i, False)):
                continue
            cue = (round(a, 2), round(b, 2), censor(text, pattern, keep.get(i, False)))
            if cue not in seen:
                seen.add(cue)
                safety_cues.append((a, b, cue[2]))
        context_srt = os.path.join(tmp, "profanity_only_safety_subs.srt")
        if cuts:
            safety_cues = cut_cues(safety_cues, cuts)
        if not safety_cues:   # a track can't be empty: one blank line at the very start
            safety_cues = [(0.0, 0.1, "\u200b")]
        write_srt(safety_cues, context_srt)
        say("Safety subtitle track will contain %d line(s) with swear words; each keeps its "
            "surrounding words and stars out the swear word." % len(safety_cues))

        lang_name = subs[sub_index]["lang"] if sub_index is not None else "eng"
        full_title = "Full Movie"
        lang_tag = iso3(lang_name)

        output = args.output or cleaned_output_path(args.input, ext=settings["format"])
        if os.path.abspath(output) == os.path.abspath(args.input):
            sys.exit("The cleaned copy would replace the original. Pick another name with -o.")
        is_mp4 = output.lower().endswith((".mp4", ".m4v", ".mov"))
        cmd = ["ffmpeg", "-y", "-i", args.input, "-i", full_srt, "-i", context_srt,
               script_flag(), graph_file]
        has_video = bool(videos)
        for k, v in videos:
            cmd += ["-map", "[v0]" if cuts else "0:v:%d" % k]
        cmd += ["-map", "[a0]", "-map", "1:0", "-map", "2:0"]
        # The movie's own subtitle tracks are never copied: the clean copy has only our two.
        if not is_mp4:
            cmd += ["-map", "0:t?"]
        if is_mp4:
            cmd += ["-c:s", "mov_text"]
        else:   # MKV: our two tracks as SRT
            cmd += ["-c:s", "srt"]
        cmd += [
                "-metadata:s:s:0", "title=" + full_title,
                "-metadata:s:s:0", "handler_name=" + full_title,
                "-metadata:s:s:0", "language=" + lang_tag, "-disposition:s:0", "default",
                "-metadata:s:s:1", "title=Mute Context",
                "-metadata:s:s:1", "handler_name=Mute Context",
                "-metadata:s:s:1", "language=" + lang_tag, "-disposition:s:1", "0",
                "-disposition:a:0", "default"]
        if has_video:   # plain flags: some rips mark the video "forced", which confuses players
            cmd += ["-disposition:v", "0", "-disposition:v:0", "default"]
        vcodec = (["-c:v", "libx264", "-crf", "18", "-preset", "medium",
                   "-pix_fmt", "yuv420p"] if args.reencode else ["-c:v", "copy"])
        if cuts and videos and not args.reencode:
            vcodec = video_encoder(videos[0][1], os.path.getsize(args.input), duration)
        cmd += vcodec + ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", "192k",
                         "-ar", "48000", "-ac", "2", "-map_metadata", "0", "-map_chapters", "-1" if cuts else "0",
                         "-metadata", "title=" + os.path.splitext(os.path.basename(output))[0]]
        if duration is not None:
            cmd += ["-t", "%.3f" % (duration - sum(b - a for a, b in cuts))]
        # ffmpeg progress is parsed by the UI to show movie-time progress and ETA.
        cmd += ["-stats", output]

        say("STAGE: Exporting cleaned movie and subtitle tracks")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace", bufsize=1)
            for line in proc.stdout:
                line = line.strip()
                if line:
                    say(line)
            rc = proc.wait()
            if rc:
                raise subprocess.CalledProcessError(rc, cmd)
        except subprocess.CalledProcessError:
            try:
                if os.path.exists(output):
                    os.remove(output)
            except OSError:
                pass
            raise
        say("STAGE: Verifying finished export")
        verify = probe(output)
        actual_subs = [x for x in verify if x.get("codec_type") == "subtitle"]
        if len(actual_subs) != 2:
            raise RuntimeError("Export finished but verification found %d subtitle tracks instead of two."
                               % len(actual_subs))
        say("Done. The new file has two subtitle tracks: Full Movie and Mute Context.")


if __name__ == "__main__":
    main()
