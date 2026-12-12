// Describing the audio and subtitle tracks inside a movie (same as the Mac app).

// Picture tracks Clean Cut can read the words from (Blu-ray and DVD).
export const READABLE_PICTURES = new Set(["hdmv_pgs_subtitle", "dvd_subtitle"]);
const IMAGE_SUBS = new Set(["hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext", "pgssub", "vobsub"]);
const EN = new Set(["en", "eng", "en-us", "en-gb", "en-ca", "en-au", "en-nz"]);
const UNKNOWN = new Set(["", "und", "unk", "unknown", "mis", "zxx"]);
const LANGS = {
  eng: "English", en: "English", spa: "Spanish", es: "Spanish", fre: "French", fra: "French", fr: "French",
  ger: "German", deu: "German", de: "German", ita: "Italian", it: "Italian", por: "Portuguese", pt: "Portuguese",
  rus: "Russian", ru: "Russian", jpn: "Japanese", ja: "Japanese", chi: "Chinese", zho: "Chinese", zh: "Chinese",
  kor: "Korean", ko: "Korean", ara: "Arabic", hin: "Hindi", dut: "Dutch", nld: "Dutch", swe: "Swedish",
  nor: "Norwegian", dan: "Danish", fin: "Finnish", pol: "Polish", tur: "Turkish", heb: "Hebrew", gre: "Greek",
  ell: "Greek", cze: "Czech", ces: "Czech", hun: "Hungarian", tha: "Thai", vie: "Vietnamese", ind: "Indonesian",
};
const AUDIO = { ac3: "Dolby Digital", eac3: "Dolby Digital Plus", dts: "DTS", truehd: "Dolby TrueHD", aac: "AAC",
  mp3: "MP3", flac: "FLAC", opus: "Opus", vorbis: "Vorbis", alac: "ALAC" };
const SUBS = { subrip: "SRT", srt: "SRT", ass: "ASS", ssa: "SSA", webvtt: "WebVTT", mov_text: "MP4 text", text: "Text",
  hdmv_pgs_subtitle: "PGS", dvd_subtitle: "VobSub", dvb_subtitle: "DVB", xsub: "XSUB", dvb_teletext: "Teletext" };
const CH = { 1: "mono", 2: "stereo", 6: "5.1", 8: "7.1" };

function langName(code) {
  code = (code || "").trim().toLowerCase();
  if (UNKNOWN.has(code)) return "Unknown language";
  return LANGS[code.split("-")[0]] || code.toUpperCase();
}

export function iso3(code) {
  const b = (code || "").trim().toLowerCase().split("-")[0];
  if (b === "en" || b === "eng") return "eng";
  return /^[a-z]{3}$/.test(b) && !UNKNOWN.has(b) ? b : "und";
}

function describe(s, index, kind) {
  const tags = s.tags || {}, disp = s.disposition || {};
  const lang = String(tags.language || "").trim().toLowerCase().replace(/_/g, "-");
  const title = String(tags.title || "").trim(), low = title.toLowerCase();
  const codec = String(s.codec_name || "unknown");
  const t = {
    index, lang, title, codec,
    english: EN.has(lang) || lang.startsWith("en-") || /\benglish\b|\beng\b/.test(low),
    forced: !!disp.forced || low.includes("forced"),
    commentary: low.includes("comment"),
    described: low.includes("audio description") || low.includes("descriptive") || !!disp.visual_impaired,
    sdh: !!disp.hearing_impaired || low.includes("sdh") || low.includes("hearing"),
    def: !!disp.default, usable: true,
  };
  const parts = [langName(lang)];
  if (kind === "audio") {
    parts.push(codec === "dts" && s.profile ? s.profile : AUDIO[codec] || codec.toUpperCase());
    if (s.channels) parts.push(CH[s.channels] || s.channels + " ch");
  } else {
    parts.push(SUBS[codec] || codec);
    t.picture = IMAGE_SUBS.has(codec);
    if (t.picture && !READABLE_PICTURES.has(codec)) t.usable = false;
  }
  if (title) parts.push("“" + title + "”");
  if (t.def) parts.push("default");
  if (t.forced) parts.push("forced");
  if (t.sdh) parts.push("SDH");
  if (t.commentary) parts.push("commentary");
  if (t.described) parts.push("audio description");
  if (t.picture) parts.push(t.usable ? "pictures" : "pictures, can’t be read");
  t.label = parts.join(" · ");
  return t;
}

export function listTracks(streams) {
  const audio = [], subs = [];
  for (const s of streams) {
    if (s.codec_type === "audio") audio.push(describe(s, audio.length, "audio"));
    else if (s.codec_type === "subtitle") subs.push(describe(s, subs.length, "subtitle"));
  }
  return { audio, subs };
}

const rank = (keys) => (a, b) => { for (const k of keys) { const x = k(a), y = k(b); if (x !== y) return x - y; } return 0; };

export function suggestAudio(audio) {
  if (!audio.length) return null;
  return [...audio].sort(rank([(t) => +!t.english, (t) => +(t.commentary || t.described), (t) => +!t.def, (t) => t.index]))[0].index;
}

// The best English subtitle track (words before pictures), or null.
export function englishTrack(subs) {
  const ok = subs.filter((t) => t.usable && t.english);
  if (!ok.length) return null;
  return ok.sort(rank([(t) => +t.forced, (t) => +!!t.picture, (t) => +t.commentary, (t) => +t.sdh, (t) => +!t.def, (t) => t.index]))[0].index;
}

// ---- subtitle files that go with a movie -------------------------------------
export const SUB_EXT = /\.(srt|vtt|ass|ssa)$/i;
export const VIDEO_EXT = /\.(mp4|mkv|m4v|mov|webm|avi)$/i;
const OTHER_LANG = /(?:^|[ ._\-[(])(?:fr|fre|fra|french|es|spa|spanish|de|ger|deu|german|it|ita|italian|pt|por|portuguese|nl|dut|dutch|ru|rus|russian|ar|ara|arabic|zh|chi|chinese|ja|jpn|japanese|ko|kor|korean|forced)(?:$|[ ._\-\])])/i;
const LANG_OK = new Set(["", "en", "eng", "english", "sdh", "hi", "cc", "full", "default"]);
const dirOf = (p) => p.slice(0, p.lastIndexOf("/") + 1);
const baseOf = (p) => p.slice(p.lastIndexOf("/") + 1);
const stemOf = (n) => n.replace(/\.[^.]+$/, "");

// all: [{file, path}] from what was dropped or picked. Best match first:
// Movie.srt, Movie.en.srt, Movie.1080p.srt, Subs/English.srt, or the only subtitle file there.
export function findSubFiles(video, all) {
  const dir = dirOf(video.path), stem = stemOf(baseOf(video.path)).toLowerCase();
  const here = all.filter((x) => SUB_EXT.test(x.path) && dirOf(x.path) === dir);
  const ranked = [];
  for (const x of here) {
    const low = stemOf(baseOf(x.path)).toLowerCase();
    if (low === stem) ranked.push([0, x]);
    else if (low.startsWith(stem + ".")) {
      const tags = low.slice(stem.length + 1).split(".");
      if (tags.every((t) => LANG_OK.has(t))) ranked.push([1, x]);
      else if (!OTHER_LANG.test(low.slice(stem.length))) ranked.push([2, x]);
    } else if (low.startsWith(stem) && !OTHER_LANG.test(low.slice(stem.length))) ranked.push([2, x]);
  }
  const found = ranked.sort((a, b) => a[0] - b[0] || a[1].path.localeCompare(b[1].path)).map((r) => r[1]);
  const inSubs = all.filter((x) => {
    if (!SUB_EXT.test(x.path) || !x.path.startsWith(dir)) return false;
    const rel = x.path.slice(dir.length), name = baseOf(x.path).toLowerCase();
    return /^(subs|sub|subtitles|subtitle)\//i.test(rel) && /(?:^|[^a-z])(?:en|eng|english)(?:[^a-z]|$)/.test(name) && !name.includes("forced");
  }).sort((a, b) => b.file.size - a.file.size);
  found.push(...inSubs);
  if (!found.length && here.length === 1) {
    const videos = all.filter((x) => VIDEO_EXT.test(x.path) && dirOf(x.path) === dir && !/\(cleaned\)/i.test(x.path));
    if (videos.length === 1 && !OTHER_LANG.test(baseOf(here[0].path))) found.push(here[0]);
  }
  return found;
}
