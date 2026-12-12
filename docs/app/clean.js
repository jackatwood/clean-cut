// Clean Cut (online): finding swear words in subtitles and lining subtitles up with the sound.
// The same rules as the Mac app (mute_profanity_v3_fixed.py), in JavaScript.
// "crap" and "jeez" are never muted here.

export const LEAD_PAD = 0.6, TAIL_PAD = 0.5, CUE_SLACK = 0.4, LINE_PAD = 0.25;

const loose = (w) => [...w].map((c) => c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "+").join("");
const root = (w) => "\\w*" + loose(w) + "\\w*";

export const RULES = {
  fuck: root("fuck"),
  shit: "\\w*s+h+i+t+(?!ake)\\w*",
  cunt: "\\w*(?<!s)c+u+n+t+\\w*",
  bitch: root("bitch"),
  bastard: root("bastard"),
  whore: root("whore"),
  slut: root("slut"),
  damn: root("damn"),
  dammit: root("damit"),
  goddam: root("goddam"),
  ass: "\\b(?:dumb|bad|jack|smart|kick|fat|hard|lazy|wise|half|tight|dead)?a+s{2,}(?:es|holes?|hats?|wipes?|faces?)?\\b",
  arse: "\\ba+r+s+e+(?:holes?|s)?\\b",
  dick: "\\bd+i+c+k+(?:s|head|heads|face|ish)?\\b",
  cock: "\\bc+o+c+k+(?:s|sucker|suckers|sucking|head)?\\b",
  pussy: "\\bp+u+s+s+(?:y|ies)\\b",
  piss: "\\bp+i+s+s+\\w*",
  hell: "\\bh+e+l+l+(?:s|a|uva|ish)?\\b",
  douche: "\\bdouch(?:e|es|ebag|ebags|ey)\\b",
  brit: "\\b(?:bollocks|bollocking|wank(?:er|ers|ing|ed)?|tosser|twats?|pricks?|bugger(?:s|ed|ing)?)\\b",
  slurs: "\\bn+i+g{2,}(?:e+r+|a+h*)s?\\b|\\bf+a+g{2,}(?:o+t+|y)s?\\b",
  sexual: "\\b(?:sex(?:y|ier|iest|ual|ually|uality|es|ed|ting)?|horny|horniest" +
          "|porn(?:o|s|ography|ographic)?|orgasms?|orgasmic|boob(?:s|ies)|tits|titty|titties" +
          "|penis(?:es)?|vaginas?|vaginal|blow ?jobs?|hand ?jobs?|erections?|masturbat\\w*)\\b",
  mild: "\\b(?:fri+ck(?:s|ed|ing|in|in'|en)?|fri+g(?:s|ged|ging|gin|gin')?|frea+k(?:ing|in|in')|eff(?:ing|in|in')?)\\b",
  god: "\\bgod\\b",
  jesus: "\\b(?:jesus|jeezus)\\b",
  christ: "\\b(?:christ|chris+akes?|christsakes?)\\b",
  lord: "\\b(?:lord|lordy)\\b",
  obscured: "(?<!\\w)(?:f[*#@$%]+(?:k\\w*|ing)|sh[*#@$%]+t\\w*|b[*#@$%]+tch\\w*|a[*#@$%]{2}(?:hole)?)(?!\\w)",
};

// God, Jesus, Christ and Lord: muted unless a line is kept after the scan.
export const HOLY_RULES = ["god", "jesus", "christ", "lord"];
const HOLY_RE = new RegExp("^(?:" + HOLY_RULES.map((n) => "(?:" + RULES[n] + ")").join("|") + ")$", "i");
export const isHoly = (w) => HOLY_RE.test(w);

// The Settings list. Spellings are starred out on purpose.
export const WORD_LABELS = [
  ["fuck", "f**k", "every form: motherf****r, f***ing ..."],
  ["shit", "sh*t", "bulls**t, sh***y ..."],
  ["cunt", "c**t", ""],
  ["bitch", "b***h", "b****y, sons of b*****s ..."],
  ["bastard", "b*****d", ""],
  ["whore", "wh**e", ""],
  ["slut", "sl*t", ""],
  ["slurs", "racial and gay slurs", ""],
  ["dick", "d**k", "d**khead ..."],
  ["cock", "c**k", "c**ks****r ..."],
  ["pussy", "p***y", ""],
  ["ass", "a**", "a**hole, jacka**, dumba** ..."],
  ["arse", "a**e", "a**ehole"],
  ["brit", "British swear words", "b*****ks, w****r, t****r, tw*t, pr*ck, b****r"],
  ["douche", "d****e", "d****ebag"],
  ["goddam", "godd**n", "godd**mit"],
  ["damn", "d**n", "d**ned, d**nit ..."],
  ["dammit", "d**mit", ""],
  ["hell", "h**l", "what the h**l ..."],
  ["piss", "p**s", "p**sed, p**sing ..."],
  ["sexual", "sexual words", "s*x, s*xy, h***y, p**n, b**bs, t*ts ..."],
  ["mild", "mild words", "fr**k, fr***ing, fr****ng, fr***ing, e**ing"],
  ["obscured", "already-starred spellings", "words the subtitles already starred out"],
];

export const DEFAULT_SETTINGS = {
  words: Object.fromEntries(WORD_LABELS.map(([r]) => [r, "mute"])),
  dick_name: true,
  extra_words: [],
  whole_line: true,
  line_pad: LINE_PAD,
  format: "mkv",
  keep_original_subs: false,
};

export function cleanSettings(data) {
  const out = JSON.parse(JSON.stringify(DEFAULT_SETTINGS));
  if (!data || typeof data !== "object") return out;
  if (data.words && typeof data.words === "object")
    for (const [k, v] of Object.entries(data.words))
      if (k in out.words && (v === "mute" || v === "allow")) out.words[k] = v;
  for (const k of ["dick_name", "whole_line", "keep_original_subs"])
    if (typeof data[k] === "boolean") out[k] = data[k];
  let words = data.extra_words;
  if (typeof words === "string") words = words.split(",");
  if (Array.isArray(words))
    out.extra_words = [...new Set(words.map((w) => String(w).trim().toLowerCase()).filter(Boolean))].sort().slice(0, 500);
  const pad = Number(data.line_pad);
  if (data.line_pad !== undefined && !isNaN(pad)) out.line_pad = Math.min(2, Math.max(0, Math.round(pad * 100) / 100));
  if (data.format === "mkv" || data.format === "mp4") out.format = data.format;
  return out;
}

const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
function wholeWord(words) {
  const e = words.map(esc).sort((a, b) => b.length - a.length);
  return "\\b(?:" + e.join("|") + ")(?:s|ed|in'?|ing|er|ers)?\\b";
}

const isUpper = (t) => t === t.toUpperCase() && t !== t.toLowerCase();

export class ProfanityFilter {
  constructor(settings) {
    const allow = new Set(Object.entries(settings.words).filter(([, v]) => v === "allow").map(([k]) => k));
    const parts = Object.entries(RULES).filter(([n]) => !allow.has(n)).map(([, r]) => r);
    if (settings.extra_words.length) parts.push(wholeWord(settings.extra_words));
    this.re = new RegExp(parts.map((p) => "(?:" + p + ")").join("|"), "gi");
    this.dickName = settings.dick_name && !allow.has("dick");
  }
  kept(word, text, keepHoly) {
    if (this.dickName && word === "Dick" && !isUpper(text)) return true;
    return keepHoly && isHoly(word);
  }
  finditer(text, keepHoly = false) {
    this.re.lastIndex = 0;
    return [...text.matchAll(this.re)]
      .filter((m) => !this.kept(m[0], text, keepHoly))
      .map((m) => ({ word: m[0], start: m.index, end: m.index + m[0].length }));
  }
  search(text, keepHoly = false) { return this.finditer(text, keepHoly).length > 0; }
  censor(text, keepHoly = false) {
    let out = "", last = 0;
    for (const m of this.finditer(text, keepHoly)) { out += text.slice(last, m.start) + "****"; last = m.end; }
    return out + text.slice(last);
  }
}

const NON_SPEECH = /\[[^\]]*\]|\([^)]*\)|[♪♫]+|^[A-Z][A-Z0-9 .'\-]{1,24}:\s*/g;
export const spoken = (t) => t.replace(NON_SPEECH, " ").replace(/\s+/g, " ").trim();

export function cueHits(cue, f, s, keepHoly) {
  const [start, end, text] = cue;
  let sp = spoken(text);
  let ms = f.finditer(sp, keepHoly);
  if (!ms.length) { sp = text.replace(/\s+/g, " ").trim(); ms = f.finditer(sp, keepHoly); }
  if (!ms.length) return [];
  if (s.whole_line) return [[Math.max(0, start - s.line_pad), end + s.line_pad, ms.map((m) => m.word).join(", ")]];
  const total = Math.max(1, sp.length), len = Math.max(0.1, end - start);
  const lo = Math.max(0, start - CUE_SLACK), hi = end + CUE_SLACK;
  return ms.map((m) => {
    const ws = start + len * m.start / total, we = start + len * m.end / total;
    let a = Math.max(lo, ws - LEAD_PAD), b = Math.min(hi, we + TAIL_PAD);
    if (b <= a) { a = Math.max(0, ws - LEAD_PAD); b = we + TAIL_PAD; }
    return [a, b, m.word];
  });
}

export function findHits(cues, f, s, keep = new Set()) {
  const hits = [];
  cues.forEach((c, i) => hits.push(...cueHits(c, f, s, keep.has(i))));
  return hits.sort((x, y) => x[0] - y[0] || x[1] - y[1]);
}

export function merge(intervals) {
  const out = [];
  for (const [a, b] of [...intervals].sort((x, y) => x[0] - y[0] || x[1] - y[1])) {
    if (out.length && a <= out[out.length - 1][1]) out[out.length - 1][1] = Math.max(out[out.length - 1][1], b);
    else out.push([a, b]);
  }
  return out;
}

// Every line with God, Jesus, Christ or Lord, for the person to keep or mute.
export function religiousLines(cues, f) {
  const out = [];
  cues.forEach(([start, , text], i) => {
    const found = f.finditer(text);
    if (!found.some((m) => isHoly(m.word))) return;
    const parts = []; let last = 0;
    for (const m of found) {
      if (m.start > last) parts.push([text.slice(last, m.start), ""]);
      parts.push([m.word, isHoly(m.word) ? "holy" : "swear"]);
      last = m.end;
    }
    if (last < text.length) parts.push([text.slice(last), ""]);
    out.push({ i, start, parts, also: found.filter((m) => !isHoly(m.word)).length });
  });
  return out;
}

// ---- subtitles ------------------------------------------------------------
const TIME_RE = /(?:(\d+):)?(\d+):(\d+)[,.](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[,.](\d+)/;
const secs = (h, m, s, ms) => (+h || 0) * 3600 + +m * 60 + +s + +(ms + "00").slice(0, 3) / 1000;

export function parseSrt(text) {
  const cues = [];
  for (const block of text.replace(/^﻿/, "").replace(/\r\n?/g, "\n").split(/\n\s*\n/)) {
    const lines = block.trim().split("\n");
    for (let i = 0; i < lines.length; i++) {
      const m = TIME_RE.exec(lines[i]);
      if (!m) continue;
      const t = lines.slice(i + 1).map((l) => l.trim()).join(" ").trim().replace(/<[^>]+>|\{[^}]*\}/g, "");
      cues.push([secs(m[1], m[2], m[3], m[4]), secs(m[5], m[6], m[7], m[8]), t]);
      break;
    }
  }
  return cues;
}

const ts = (t) => {
  let ms = Math.round(t * 1000);
  const h = Math.floor(ms / 3600000); ms -= h * 3600000;
  const m = Math.floor(ms / 60000); ms -= m * 60000;
  const s = Math.floor(ms / 1000); ms -= s * 1000;
  const p = (n, w = 2) => String(n).padStart(w, "0");
  return `${p(h)}:${p(m)}:${p(s)},${p(ms, 3)}`;
};
export const writeSrt = (cues) => cues.map(([a, b, t], i) => `${i + 1}\n${ts(a)} --> ${ts(b)}\n${t}\n`).join("\n");

// Text in any common encoding (UTF-8, UTF-16, Windows-1252).
export function decodeText(buf) {
  const u = new Uint8Array(buf);
  if (u[0] === 0xff && u[1] === 0xfe) return new TextDecoder("utf-16le").decode(u);
  if (u[0] === 0xfe && u[1] === 0xff) return new TextDecoder("utf-16be").decode(u);
  try { return new TextDecoder("utf-8", { fatal: true }).decode(u); }
  catch { return new TextDecoder("windows-1252").decode(u); }
}

// ---- lining a subtitle file up with the movie's sound -----------------------
export const SYNC_STEP = 0.1, SYNC_RANGE = 90;
const SYNC_RATES = [1, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25];

// levels: RMS level of the voice band for each 0.1 s. Returns 1 where louder than usual.
export function speechFromLevels(levels) {
  const cut = [...levels].sort((a, b) => a - b)[Math.floor(levels.length * 0.5)];
  return Uint8Array.from(levels, (v) => (v > cut ? 1 : 0));
}

function cueIntervals(cues, rate, lo, hi) {
  const iv = [];
  for (const [a, b, t] of cues) {
    if (!spoken(t)) continue;
    const i = Math.max(Math.floor(a * rate / SYNC_STEP), lo), j = Math.min(Math.floor(b * rate / SYNC_STEP), hi);
    if (j > i) iv.push([i, j]);
  }
  return merge(iv);
}

function bestShift(P, iv, lo, hi, limit) {
  let total = 0;
  for (const [i, j] of iv) total += j - i;
  total = total || 1;
  const scores = [];
  for (let s = -limit; s <= limit; s++) {
    let v = 0;
    for (const [i, j] of iv) {
      const a = Math.max(i + s, lo), b = Math.min(j + s, hi);
      if (b > a) v += P[b] - P[a];
    }
    scores.push([v, s]);
  }
  const vals = scores.map((x) => x[0]);
  const mean = vals.reduce((x, y) => x + y, 0) / vals.length;
  const sd = Math.sqrt(vals.reduce((x, y) => x + (y - mean) ** 2, 0) / vals.length) || 1;
  let [best, shift] = scores[0];
  for (const [v, s] of scores) if (v > best || (v === best && s > shift)) { best = v; shift = s; }
  let far = 0;
  for (const [v, s] of scores) if (Math.abs(s - shift) * SYNC_STEP >= 3 && v > far) far = v;
  return { shift, z: (best - mean) / sd, share: best / total, far: far / total };
}

const fits = (r) => r.z >= 6 || (r.z >= 4 && r.share >= 0.7 && r.share - r.far >= 0.15);

// Returns {rate, offset} or null when nothing fits well enough to be sure.
export function syncCues(cues, speech) {
  const F = speech.length;
  const P = new Int32Array(F + 1);
  for (let k = 0; k < F; k++) P[k + 1] = P[k] + speech[k];
  const limit = Math.min(Math.floor(SYNC_RANGE / SYNC_STEP), Math.max(10, Math.floor(F / 2)));
  const results = SYNC_RATES.map((rate) => ({ rate, ...bestShift(P, cueIntervals(cues, rate, 0, F), 0, F, limit) }));
  let best = results.reduce((a, b) => (b.z > a.z ? b : a));
  const plain = results[0];
  if (plain.z >= best.z * 0.97 && fits(plain)) best = plain;
  if (!fits(best)) return null;
  // The two halves of the movie must agree, or it's a different cut of the film.
  const half = Math.floor(F / 2), rate = best.rate;
  const first = cues.filter((c) => c[1] * rate < half * SYNC_STEP).length;
  const second = cues.filter((c) => c[0] * rate >= half * SYNC_STEP).length;
  if (first > 20 && second > 20) {
    const s1 = bestShift(P, cueIntervals(cues, rate, 0, half), 0, half, limit).shift;
    const s2 = bestShift(P, cueIntervals(cues, rate, half, F), half, F, limit).shift;
    if (Math.abs(s1 - s2) * SYNC_STEP > 1) return null;
  }
  return { rate, offset: best.shift * SYNC_STEP };
}

// ---- naming the cleaned movie ------------------------------------------------
export function guessTitle(fileName) {
  let name = fileName.replace(/\.[^.]+$/, "").replace(/\.clean$/i, "").replace(/[._]+/g, " ");
  let year = null;
  const m = /[([ ]((?:19|20)\d\d)(?:[)\] ]|$)/.exec(" " + name);
  if (m) { year = +m[1]; name = name.slice(0, Math.max(0, m.index - 1)); }
  name = name.split(/\b(?:1080p|2160p|720p|480p|4k|bluray|blu ray|brrip|bdrip|web ?dl|webrip|hdrip|dvdrip|x264|x265|h264|hevc|remux|extended|unrated)\b/i)[0];
  return { title: name.replace(/[\s\-[(]+$/, "").trim(), year };
}

export async function officialTitle(fileName) {
  const { title, year } = guessTitle(fileName);
  if (!title) return fileName.replace(/\.[^.]+$/, "");
  const fallback = title === title.toLowerCase() ? title.replace(/\b\w/g, (c) => c.toUpperCase()) : title;
  const norm = (t) => t.toLowerCase().replace(/&/g, "and").replace(/['’]/g, "").replace(/[^a-z0-9]+/g, " ").trim();
  try {
    const q = encodeURIComponent((title + (year ? " " + year : "")).toLowerCase().trim());
    const ctl = new AbortController(); setTimeout(() => ctl.abort(), 8000);
    const r = await fetch(`https://v3.sg.media-imdb.com/suggestion/x/${q}.json`, { signal: ctl.signal });
    const items = (await r.json()).d || [];
    for (const it of items) {
      if (!["movie", "tvMovie", "video", "tvSpecial", "short"].includes(it.qid)) continue;
      if (year && it.y && Math.abs(it.y - year) > 1) continue;
      const a = norm(it.l || ""), b = norm(title);
      if (a && a.replace(/^the|\s/g, "") === b.replace(/^the|\s/g, "")) return it.l;
    }
  } catch (e) { /* offline or blocked: use the file name */ }
  return fallback;
}

export const safeName = (title) =>
  title.replace(/\s*:\s*/g, " - ").replace(/[/\\?%*|"<>\x00-\x1f]/g, "").replace(/^[ .]+|[ .]+$/g, "") || "Movie";
