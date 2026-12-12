// Clean Cut online: everything runs in this browser tab. The movie is never uploaded.
import { FFmpeg } from "./ffmpeg/index.js";
import * as C from "./clean.js";
import { listTracks, suggestAudio, englishTrack, findSubFiles, iso3, SUB_EXT, VIDEO_EXT } from "./tracks.js";
import * as P from "./pictures.js";
import { readPictures, stopReader } from "./ocr.js";

const $ = (s, el = document) => el.querySelector(s);
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const plural = (n, one, many) => n + " " + (n === 1 ? one : many);
const clock = (s) => { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); };
const gb = (b) => b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : Math.max(1, Math.round(b / 1e6)) + " MB";
const BIG = 2e9;   // past this, the browser may run out of memory

// ---- settings (kept in this browser) -----------------------------------------
const KEY = "cleancut-settings";
let SET = C.cleanSettings(JSON.parse(localStorage.getItem(KEY) || "null"));
const saveSettings = () => { SET = C.cleanSettings(SET); localStorage.setItem(KEY, JSON.stringify(SET)); toast("Saved"); };

// ---- ffmpeg, running inside the page ---------------------------------------------
let ff = null, mounted = null, logSink = null;
const logTail = [];

async function engine(job) {
  if (!ff) {
    job.stage = "Getting Clean Cut ready (the first time, this downloads about 32 MB)"; draw();
    const f = new FFmpeg();
    f.on("log", ({ message }) => { logTail.push(message); if (logTail.length > 60) logTail.shift(); if (logSink) logSink(message); });
    await f.load({ coreURL: new URL("./core/ffmpeg-core.js", import.meta.url).href,
                   wasmURL: new URL("./core/ffmpeg-core.wasm", import.meta.url).href });
    ff = f; mounted = null;
  }
  checkpoint(job);
  if (mounted !== job.file) {
    try { await ff.unmount("/in"); } catch (e) { /* nothing mounted yet */ }
    try { await ff.createDir("/in"); } catch (e) { /* already there */ }
    await ff.mount("WORKERFS", { files: [job.file] }, "/in");
    mounted = job.file;
  }
  return ff;
}

function stopEngine() {   // Cancel: stops whatever ffmpeg is doing, right away
  stopReader();
  if (ff) { try { ff.terminate(); } catch (e) { /* already stopped */ } }
  ff = null; mounted = null;
}

class Cancelled extends Error {}
const checkpoint = (job) => { if (job.cancelled) throw new Cancelled(); };

async function run(job, args, onLog) {
  const f = await engine(job);
  logSink = onLog || null;
  logTail.length = 0;
  let code;
  try { code = await f.exec(args); }
  catch (e) { checkpoint(job); throw e; }
  finally { logSink = null; }
  checkpoint(job);
  if (code !== 0) {
    const err = new Error("ffmpeg stopped with an error.");
    err.detail = logTail.slice(-15).join("\n");
    throw err;
  }
}

async function readText(path) { return C.decodeText((await ff.readFile(path)).buffer); }

// ---- the movie being cleaned -----------------------------------------------------
let job = null;
let dropped = [];   // every file from the last drop or pick: [{file, path}]

function newJob(video, all) {
  return { id: Date.now(), file: video.file, path: "/in/" + video.file.name, status: "probing", stage: "Reading the movie",
           subFiles: findSubFiles(video, all), audio: [], subs: [], duration: 0, cancelled: false };
}

async function addFiles(items) {
  const videos = items.filter((x) => VIDEO_EXT.test(x.path));
  const subFiles = items.filter((x) => SUB_EXT.test(x.path));
  if (!videos.length) {
    if (subFiles.length && job && job.status === "choose") { for (const s of subFiles) addSubFile(s); return; }
    return toast("That isn’t a movie file. Drop an MP4 or MKV.", true);
  }
  if (job && !["choose", "done", "failed", "cancelled"].includes(job.status)) return toast("Clean Cut is still working on " + job.file.name + ". Cancel it first.", true);
  if (job && job.url) URL.revokeObjectURL(job.url);
  if (videos.length > 1) toast("One movie at a time online. Starting with " + videos[0].file.name + ".");
  dropped = items;
  job = newJob(videos[0], items);
  document.body.classList.add("has-job");
  draw();
  try {
    await probe(job);
    job.status = "choose"; job.stage = "Pick the tracks to use";
  } catch (e) { return fail(job, e); }
  draw();
}

async function probe(j) {
  const f = await engine(j);
  logTail.length = 0;
  try { await f.deleteFile("/probe.json"); } catch (e) { /* not there yet */ }
  // ffprobe here reports -1 even when it worked, so judge it by what it wrote.
  await f.ffprobe(["-v", "error", "-print_format", "json", "-show_streams", "-show_format", j.path, "-o", "/probe.json"]);
  checkpoint(j);
  let info;
  try { info = JSON.parse(await readText("/probe.json")); } catch (e) { info = null; }
  if (!info || !(info.streams || []).length) throw Object.assign(new Error("I can’t read that file as a movie."), { detail: logTail.slice(-10).join("\n") });
  const { audio, subs } = listTracks(info.streams || []);
  if (!audio.length) throw new Error("This file has no audio track, so there’s nothing to mute.");
  j.audio = audio; j.subs = subs;
  j.duration = parseFloat((info.format || {}).duration) || 0;
  j.audioPick = suggestAudio(audio);
  const en = englishTrack(subs);
  j.subPick = en !== null ? "t" + en : j.subFiles.length ? "f0" : "";
  if (en === null) {
    j.subNote = !subs.length ? "This movie has no subtitles built in."
      : subs.some((t) => t.usable) ? "This movie has no English subtitles built in."
      : "This movie’s built-in subtitles are a kind of picture Clean Cut can’t read.";
  }
}

function addSubFile(item) {
  let k = job.subFiles.findIndex((x) => x.file === item.file);
  if (k < 0) { job.subFiles.push(item); k = job.subFiles.length - 1; }
  job.subPick = "f" + k;
  draw();
}

async function start() {
  const j = job;
  if (!j || j.status !== "choose" || !j.subPick) return;
  j.status = "scanning"; j.stage = "Reading the subtitles"; j.cancelled = false;
  draw();
  try {
    await scan(j);
    checkpoint(j);
    if (j.religious.length) { j.status = "review"; j.stage = "Your call"; draw(); return; }
    await save(j);
  } catch (e) { if (e instanceof Cancelled || j.cancelled) return cancelled(j); fail(j, e); }
}

async function scan(j) {
  let cues;
  if (j.subPick[0] === "t") {
    const t = j.subs[+j.subPick.slice(1)];
    j.subNote = "";
    if (t.picture) cues = await readPictureTrack(j, t);
    else {
      await run(j, ["-y", "-v", "error", "-i", j.path, "-map", "0:s:" + t.index, "-c:s", "srt", "/subs.srt"]);
      cues = C.parseSrt(await readText("/subs.srt"));
    }
    j.lang = t.lang || "eng";
  } else {
    const item = j.subFiles[+j.subPick.slice(1)];
    const text = C.decodeText(await item.file.arrayBuffer());
    if (/\.srt$/i.test(item.file.name)) cues = C.parseSrt(text);
    else {
      const ext = item.file.name.match(/\.[^.]+$/)[0].toLowerCase();
      await engine(j);
      await ff.writeFile("/sub" + ext, new TextEncoder().encode(text));
      await run(j, ["-y", "-v", "error", "-i", "/sub" + ext, "-c:s", "srt", "/subs.srt"]);
      cues = C.parseSrt(await readText("/subs.srt"));
    }
    j.lang = "eng";
    if (!cues.length) throw new Error(item.file.name + " has no readable subtitle lines.");
    j.subNote = "";
    if (cues.length >= 20) {
      j.stage = "Checking the subtitle file’s timing against the movie"; draw();
      const audio = j.audio[j.audioPick].index;
      await run(j, ["-hide_banner", "-stats", "-i", j.path, "-map", "0:a:" + audio, "-vn", "-ac", "1", "-af",
        "aresample=16000,highpass=f=250,lowpass=f=3500,asetnsamples=n=1600:p=0,astats=metadata=1:reset=1," +
        "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=/levels.txt", "-f", "null", "-"],
        (line) => progressFrom(j, line));
      const levels = (await readText("/levels.txt")).split("\n").filter((l) => l.startsWith("lavfi.astats.Overall.RMS_level="))
        .map((l) => { const v = l.split("=")[1]; return /inf|nan/.test(v) ? -120 : parseFloat(v); });
      j.percent = null;
      const fit = levels.length ? C.syncCues(cues, C.speechFromLevels(levels)) : null;
      if (!fit) j.subNote = "Clean Cut couldn’t confirm that " + item.file.name + " matches this movie, so it used the timing as it is. Check the muted lines.";
      else {
        const moved = fit.rate === 1 && Math.abs(fit.offset) < 0.15 ? 0 : fit.offset;
        if (moved) {
          cues = cues.map(([a, b, t]) => [a * fit.rate + fit.offset, b * fit.rate + fit.offset, t]).filter((c) => c[1] > 0).map(([a, b, t]) => [Math.max(0, a), b, t]);
          j.subNote = item.file.name + " was re-timed " + (moved > 0 ? "+" : "") + moved.toFixed(1) + " seconds to fit this movie.";
        } else j.subNote = item.file.name + " fits this movie.";
      }
    }
  }
  if (!cues.length) throw new Error("The subtitles have no readable lines.");
  checkpoint(j);
  j.stage = "Finding swear words"; draw();
  j.cues = cues;
  j.settings = C.cleanSettings(SET);
  j.filter = new C.ProfanityFilter(j.settings);
  j.religious = C.religiousLines(cues, j.filter);
  j.keep = new Set();
  workOutMutes(j);
}

// Blu-ray / DVD picture subtitles: copy the pictures out, then read the words in each one.
async function readPictureTrack(j, t) {
  j.stage = "Copying out the picture subtitles"; j.percent = null; draw();
  const dvd = t.codec === "dvd_subtitle", map = ["-map", "0:s:" + t.index, "-c", "copy"];
  const args = ["-y", "-hide_banner", "-stats", "-i", j.path, ...map, "-f", "data", "/pics.bin", ...map, "-f", "framecrc", "/pics.crc"];
  if (dvd) args.push(...map, "-f", "matroska", "/pics.mkv");
  await run(j, args, (line) => progressFrom(j, line));
  const packets = P.splitPackets(await ff.readFile("/pics.bin"), P.parsePackets(await readText("/pics.crc")));
  let events;
  if (dvd) {
    const head = await ff.readFile("/pics.mkv");
    events = P.dvdEvents(packets, P.dvdPalette(new TextDecoder("latin1").decode(head.subarray(0, 65536))));
  } else events = P.pgsEvents(packets);
  for (const f of ["/pics.bin", "/pics.crc", "/pics.mkv"]) { try { await ff.deleteFile(f); } catch (e) { /* not there */ } }
  if (!events.length) throw new Error("This subtitle track has no pictures in it.");
  checkpoint(j);
  j.stage = "Getting the text reader ready (the first time, this downloads about 7 MB)"; j.percent = null; j.at = 0; draw();
  const cues = await readPictures(events, {
    isCancelled: () => j.cancelled,
    onReady: () => { if (j.cancelled) return; j.stage = "Reading the words in the picture subtitles"; draw(); },
    onProgress: (done, total) => { if (j.cancelled) return; j.percent = Math.min(99, Math.round(done / total * 100)); j.count = done + " of " + total + " pictures"; drawProgress(); },
  }).catch((e) => { checkpoint(j); throw e; });
  j.count = ""; j.percent = null;
  checkpoint(j);
  if (!cues.length) throw new Error("Clean Cut couldn’t read any words in these picture subtitles.");
  j.subNote = "The words were read from picture subtitles (" + plural(cues.length, "line", "lines") + "). A word can be misread now and then, so check the muted lines.";
  return cues;
}

function workOutMutes(j) {
  j.hits = C.findHits(j.cues, j.filter, j.settings, j.keep);
  j.mutes = C.merge(j.hits.map(([a, b]) => [a, b]));
  j.lines = [];
  j.cues.forEach(([a, , t], i) => { if (j.filter.search(t, j.keep.has(i))) j.lines.push([a, j.filter.censor(t, j.keep.has(i))]); });
}

function progressFrom(j, line) {
  const m = /time=(\d+):(\d+):(\d+(?:\.\d+)?)/.exec(line);
  if (m && j.duration) {
    const t = +m[1] * 3600 + +m[2] * 60 + +m[3];
    j.percent = Math.min(99, Math.round(t / j.duration * 100));
    j.at = t; drawProgress();
  }
}

async function save(j) {
  j.status = "saving"; j.stage = "Looking up the movie’s name"; j.percent = null; draw();
  const name = C.safeName(await C.officialTitle(j.file.name)) + " (cleaned)." + j.settings.format;
  checkpoint(j);
  if (!j.mutes.length) { j.status = "done"; j.stage = "Nothing to mute"; j.outName = ""; draw(); return; }
  j.stage = "Saving the clean copy"; draw();
  const f = await engine(j);
  const enc = new TextEncoder();
  const full = j.cues.map(([a, b, t], i) => [a, b, j.filter.censor(t, j.keep.has(i))]);
  const seen = new Set(), context = [];
  j.cues.forEach(([a, b, t], i) => {
    if (!j.filter.search(t, j.keep.has(i))) return;
    const c = j.filter.censor(t, j.keep.has(i)), k = a.toFixed(2) + "|" + b.toFixed(2) + "|" + c;
    if (!seen.has(k)) { seen.add(k); context.push([a, b, c]); }
  });
  await f.writeFile("/full.srt", enc.encode(C.writeSrt(full)));
  await f.writeFile("/context.srt", enc.encode(C.writeSrt(context)));
  const audio = j.audio[j.audioPick].index;
  const mute = j.mutes.map(([a, b]) => `volume=0:enable='between(t,${a.toFixed(3)},${b.toFixed(3)})'`).join(",");
  await f.writeFile("/filter.txt", enc.encode(`[0:a:${audio}]${mute}[a0]`));
  const mp4 = j.settings.format === "mp4", lang = iso3(j.lang), out = "/out." + j.settings.format;
  const args = ["-y", "-hide_banner", "-stats", "-i", j.path, "-i", "/full.srt", "-i", "/context.srt", "-filter_complex_script", "/filter.txt",
    "-map", "0:v?", "-map", "[a0]", "-map", "1:0", "-map", "2:0"];
  if (j.settings.keep_original_subs) {
    if (mp4) j.subs.filter((t) => t.usable && !t.picture).forEach((t) => args.push("-map", "0:s:" + t.index));
    else args.push("-map", "0:s?");
  }
  if (!mp4) args.push("-map", "0:t?");
  args.push(...(mp4 ? ["-c:s", "mov_text"] : ["-c:s", "copy", "-c:s:0", "srt", "-c:s:1", "srt"]));
  args.push("-metadata:s:s:0", "title=Full Movie", "-metadata:s:s:0", "handler_name=Full Movie", "-metadata:s:s:0", "language=" + lang,
    "-disposition:s:0", "default", "-metadata:s:s:1", "title=Mute Context", "-metadata:s:s:1", "handler_name=Mute Context",
    "-metadata:s:s:1", "language=" + lang, "-disposition:s:1", "0",
    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-map_metadata", "0", "-map_chapters", "0",
    "-metadata", "title=" + name.replace(/\.[^.]+$/, ""));
  if (j.duration) args.push("-t", j.duration.toFixed(3));
  args.push(out);
  j.percent = 0; drawProgress();
  await run(j, args, (line) => progressFrom(j, line));
  j.stage = "Getting the file ready to download"; j.percent = 100; draw();
  const data = await f.readFile(out);
  checkpoint(j);
  stopEngine();   // frees the memory the movie used
  j.url = URL.createObjectURL(new Blob([data], { type: mp4 ? "video/mp4" : "video/x-matroska" }));
  j.outName = name;
  j.status = "done"; j.stage = "Done";
  draw();
  download(j);
}

function download(j) {
  const a = el("a"); a.href = j.url; a.download = j.outName; document.body.appendChild(a); a.click(); a.remove();
}

function cancel() {
  if (!job) return;
  job.cancelled = true;
  stopEngine();
  cancelled(job);
}

function cancelled(j) { j.count = ""; j.status = "cancelled"; j.stage = "Cancelled"; j.percent = null; draw(); }

function fail(j, e) {
  if (j.cancelled) return cancelled(j);
  stopEngine();
  j.status = "failed"; j.stage = "Didn’t finish";
  j.error = e && e.message || String(e);
  if (/memory|OOM|Out of bounds|RangeError|allocation/i.test(j.error + " " + (e && e.detail || "")) || (j.file.size > BIG && j.status === "failed" && !e.detail))
    j.error = "Your browser ran out of memory for this " + gb(j.file.size) + " movie. Try a smaller copy, or use the Mac app, which has no size limit.";
  j.detail = e && e.detail || "";
  draw();
}

// ---- drawing the page ----------------------------------------------------------------
const STATE = { probing: "Reading", choose: "Pick tracks", scanning: "Scanning", review: "Your call", saving: "Saving",
  done: "Done", failed: "Didn’t finish", cancelled: "Cancelled" };

function draw() {
  const box = $("#job");
  box.hidden = !job;
  if (!job) return;
  const j = job;
  box.dataset.status = j.status;
  box.replaceChildren();
  const top = el("div", "job-top");
  top.append(el("h3", "title", j.file.name), el("span", "state", STATE[j.status]));
  box.append(top);
  const size = el("p", "note", gb(j.file.size) + (j.duration ? " · " + clock(j.duration) : ""));
  box.append(size);

  if (j.status === "choose") return drawChoose(box, j);
  if (["probing", "scanning", "saving"].includes(j.status)) {
    box.append(el("p", "note stage", j.stage));
    const reel = el("div", "reel" + (j.percent == null ? " scanning" : ""));
    reel.append(el("div", "fill"));
    box.append(reel, el("div", "scale"));
    drawProgress();
    if (j.subNote && j.status === "saving") box.append(el("p", "note", j.subNote));
    const acts = el("div", "acts"), b = el("button", "btn quiet", "Cancel");
    b.onclick = cancel; acts.append(b); box.append(acts);
    return;
  }
  if (j.status === "review") return drawReview(box, j);
  if (j.status === "done") return drawDone(box, j);
  if (j.status === "failed") {
    box.append(el("p", "note bad", j.error));
    if (j.detail) { const d = el("details", "tech"); d.append(el("summary", "", "Technical details"), el("pre", "", j.detail)); box.append(d); }
  }
  if (j.status === "cancelled") box.append(el("p", "note", "Stopped. Nothing was saved."));
  const acts = el("div", "acts");
  const again = el("button", "btn quiet", "Start over with this movie");
  again.onclick = () => { job = null; addFiles(dropped.length ? dropped : [{ file: j.file, path: j.file.name }]); };
  acts.append(again);
  box.append(acts);
}

function drawProgress() {
  const j = job, box = $("#job");
  if (!j || !box) return;
  const fill = $(".reel .fill", box), scale = $(".scale", box);
  if (fill && j.percent != null) { $(".reel", box).classList.remove("scanning"); fill.style.width = j.percent + "%"; }
  if (scale) scale.textContent = j.percent != null ? j.percent + "%" + (j.count ? " · " + j.count : j.at ? " · " + clock(j.at) + " of " + clock(j.duration) : "") : "";
}

function drawChoose(box, j) {
  box.append(el("p", "note", "Clean Cut reads the subtitles to find swear words, then mutes them in the sound."));
  const pick = el("div", "pick");
  const audio = el("label", "", "Sound"), asel = el("select");
  j.audio.forEach((t) => { const o = el("option", "", t.label); o.value = t.index; o.selected = t.index === j.audioPick; asel.append(o); });
  asel.onchange = () => { j.audioPick = +asel.value; };
  audio.append(asel);
  const subs = el("label", "", "Subtitles"), ssel = el("select");
  j.subs.forEach((t) => { const o = el("option", "", "Built in: " + t.label); o.value = "t" + t.index; o.disabled = !t.usable; ssel.append(o); });
  j.subFiles.forEach((x, k) => { const o = el("option", "", "File: " + x.path.split("/").slice(-2).join("/")); o.value = "f" + k; ssel.append(o); });
  const choose = el("option", "", "Choose a subtitle file…"); choose.value = "pick"; ssel.append(choose);
  if (!j.subPick) { const none = el("option", "", "No subtitles to read"); none.value = ""; none.disabled = true; ssel.prepend(none); }
  ssel.value = j.subPick;
  ssel.onchange = () => { if (ssel.value === "pick") { ssel.value = j.subPick; $("#subPicker").click(); } else { j.subPick = ssel.value; draw(); } };
  subs.append(ssel);
  pick.append(audio, subs);
  let hint = "";
  const picked = j.subPick[0] === "t" ? j.subs[+j.subPick.slice(1)] : null;
  if (j.subPick[0] === "f") hint = "Clean Cut checks the file against the movie’s sound and lines it up if the timing is off.";
  else if (picked && picked.picture) hint = "These subtitles are pictures. Clean Cut reads the words in each one, which adds a few minutes. The first time, it downloads about 7 MB more.";
  else if (!j.subPick) hint = (j.subNote || "") + " Add the movie’s English subtitle file (.srt) to clean it. You can find one by searching the movie’s name and “srt”. The Mac app can also make subtitles from the sound.";
  else if (j.subNote) hint = j.subNote;
  if (hint) pick.append(el("p", "note gen-hint", hint.trim()));
  box.append(pick);
  if (j.file.size > BIG) box.append(el("p", "note warn", "This movie is " + gb(j.file.size) + ". Browsers can usually handle up to about 2 GB, so it may not finish. The Mac app has no size limit."));
  const acts = el("div", "acts");
  if (j.subPick) { const go = el("button", "btn blue", "Clean this movie"); go.onclick = start; acts.append(go); }
  else { const add = el("button", "btn blue", "Add a subtitle file"); add.onclick = () => $("#subPicker").click(); acts.append(add); }
  const c = el("button", "btn quiet", "Cancel"); c.onclick = () => { cancel(); job = null; document.body.classList.remove("has-job"); draw(); };
  acts.append(c);
  box.append(acts);
}

function drawReview(box, j) {
  box.append(el("p", "note", (j.subNote ? j.subNote + " " : "") + "Scan finished. Before saving, choose which lines with God, Jesus, Christ or Lord to keep."));
  const wrap = el("div", "review");
  const head = el("div", "rv-head");
  head.append(el("b", "", plural(j.religious.length, "line has", "lines have") + " God, Jesus, Christ or Lord"));
  const bulk = el("span", "bulk");
  const ma = el("button", "link", "Mute all"), ka = el("button", "link", "Keep all");
  ma.onclick = () => { j.keep = new Set(); draw(); };
  ka.onclick = () => { j.keep = new Set(j.religious.map((r) => r.i)); draw(); };
  bulk.append(ma, ka); head.append(bulk);
  wrap.append(head, el("p", "rv-note", "All are set to Mute. Switch any you want to hear to Keep."));
  const list = el("ul", "rv-list");
  for (const r of j.religious) {
    const li = el("li", j.keep.has(r.i) ? "kept" : "");
    const line = el("div", "rv-line");
    for (const [text, kind] of r.parts) {
      if (!kind) line.append(text);
      else line.append(el("mark", kind, kind === "swear" ? "****" : text));
    }
    if (r.also && j.settings.whole_line) line.append(el("small", "", "This line has another swear word, so it stays silent anyway."));
    const seg = el("div", "seg");
    for (const [label, val] of [["Mute", false], ["Keep", true]]) {
      const b = el("button", val ? "" : "mute", label); b.type = "button";
      b.setAttribute("aria-pressed", String(j.keep.has(r.i) === val));
      b.onclick = () => { val ? j.keep.add(r.i) : j.keep.delete(r.i); draw(); };
      seg.append(b);
    }
    li.append(el("time", "", clock(r.start)), line, seg);
    list.append(li);
  }
  wrap.append(list);
  box.append(wrap);
  const acts = el("div", "acts");
  const go = el("button", "btn blue", "Save the clean copy");
  go.onclick = async () => { workOutMutes(j); try { await save(j); } catch (e) { if (e instanceof Cancelled || j.cancelled) return cancelled(j); fail(j, e); } };
  const c = el("button", "btn quiet", "Cancel"); c.onclick = cancel;
  acts.append(go, c); box.append(acts);
}

function drawDone(box, j) {
  if (!j.outName) { box.append(el("p", "note", "No swear words found. Squeaky clean already, so there’s nothing to save.")); }
  else {
    box.append(el("p", "note", plural(j.mutes.length, "quiet moment", "quiet moments") + ". Saved to your Downloads as “" + j.outName + "”. It has two subtitle tracks: Full Movie and Mute Context."));
    if (j.subNote) box.append(el("p", "note", j.subNote));
    const reel = el("div", "reel");
    for (const [a, b] of j.mutes) { const i = el("i"); i.style.left = (a / j.duration * 100) + "%"; i.style.width = Math.max(0.3, (b - a) / j.duration * 100) + "%"; reel.append(i); }
    const scale = el("div", "scale"); scale.append(el("span", "", "0:00"), el("span", "", clock(j.duration)));
    box.append(reel, scale);
    const d = el("details", "lines-box"); d.append(el("summary", "", "See the " + plural(j.lines.length, "muted line", "muted lines")));
    const ul = el("ul", "lines");
    for (const [a, t] of j.lines) {
      const li = el("li"); li.append(el("time", "", clock(a)));
      const span = el("span");
      t.split(/(\*\*\*\*)/).forEach((part) => span.append(part === "****" ? el("mark", "", "****") : part));
      li.append(span); ul.append(li);
    }
    d.append(ul); box.append(d);
  }
  const acts = el("div", "acts");
  if (j.url) { const again = el("button", "btn blue", "Download again"); again.onclick = () => download(j); acts.append(again); }
  const next = el("button", "btn quiet", "Clean another movie"); next.onclick = () => $("#picker").click();
  acts.append(next); box.append(acts);
}

// ---- Settings ------------------------------------------------------------------------------
function seg(options, value, onPick, muteFirst) {
  const s = el("div", "seg");
  for (const [label, val] of options) {
    const b = el("button", muteFirst && val === options[0][1] ? "mute" : "", label); b.type = "button";
    b.setAttribute("aria-pressed", String(value === val));
    b.onclick = () => { onPick(val); [...s.children].forEach((x) => x.setAttribute("aria-pressed", String(x === b))); };
    s.append(b);
  }
  return s;
}

function row(title, note, control) {
  const r = el("div", "row"), t = el("div");
  t.append(el("b", "", title)); if (note) t.append(el("small", "", note));
  r.append(t, control); return r;
}

function switchCtl(on, onChange) {
  const l = el("label", "switch"), i = el("input"); i.type = "checkbox"; i.checked = on;
  i.onchange = () => onChange(i.checked); l.append(i, el("span")); return l;
}

let wordsOpen = false;
function drawSettings() {
  const box = $("#settings");
  box.replaceChildren();
  const top = el("div", "set-top"), h = el("div");
  h.append(el("h2", "", "Settings"), el("p", "", "Saved in this browser as you go. They apply to the next movie you clean."));
  const back = el("button", "btn quiet", "Done"); back.onclick = closeSettings;
  top.append(h, back); box.append(top);

  // Words: hidden until asked for, and starred out even then
  const words = el("section", "card");
  const wh = el("div", "card-head"); wh.append(el("h3", "", "Words to mute"));
  words.append(wh);
  const allowed = Object.values(SET.words).filter((v) => v === "allow").length;
  words.append(el("p", "card-note", "Every swear word is muted" + (allowed ? ", except " + plural(allowed, "group", "groups") + " you allowed" : "") +
    ". God, Jesus, Christ and Lord are handled after each scan, line by line."));
  const toggle = el("button", "btn quiet", wordsOpen ? "Hide the word list" : "Show the word list");
  toggle.onclick = () => { wordsOpen = !wordsOpen; drawSettings(); };
  words.append(toggle);
  if (wordsOpen) {
    const bulk = el("div", "bulk"); bulk.style.margin = "14px 0 4px";
    const ma = el("button", "link", "Mute all"), aa = el("button", "link", "Allow all");
    ma.onclick = () => { for (const k in SET.words) SET.words[k] = "mute"; saveSettings(); drawSettings(); };
    aa.onclick = () => { for (const k in SET.words) SET.words[k] = "allow"; saveSettings(); drawSettings(); };
    bulk.append(ma, aa); words.append(bulk);
    const rows = el("div", "rows");
    for (const [id, label, note] of C.WORD_LABELS)
      rows.append(row(label, note, seg([["Mute", "mute"], ["Allow", "allow"]], SET.words[id], (v) => { SET.words[id] = v; saveSettings(); }, true)));
    words.append(rows);
    words.append(row("Leave the name alone", "With a capital D, d**k is left alone as a name (like Moby D**k). Lower-case follows the setting above.",
      switchCtl(SET.dick_name, (v) => { SET.dick_name = v; saveSettings(); })));
  }
  box.append(words);

  const extra = el("section", "card");
  extra.append(el("h3", "", "More words to mute"), el("p", "card-note", "Separate words with commas. Each also catches -s, -ed, -ing and -er endings."));
  const f = el("input", "field"); f.placeholder = "for example: heck, gosh, shut up"; f.spellcheck = false; f.value = SET.extra_words.join(", ");
  f.onchange = () => { SET.extra_words = f.value; saveSettings(); f.value = SET.extra_words.join(", "); };
  extra.append(f); box.append(extra);

  const how = el("section", "card"); how.append(el("h3", "", "How it mutes"));
  how.append(row("What goes quiet", "The whole line never misses a word. Just the word keeps more dialogue but can let a bit slip through.",
    seg([["Whole line", true], ["Just the word", false]], SET.whole_line, (v) => { SET.whole_line = v; saveSettings(); })));
  const sl = el("div", "slider"), range = el("input"), out = el("output");
  range.type = "range"; range.min = 0; range.max = 1; range.step = 0.05; range.value = SET.line_pad;
  out.textContent = (+SET.line_pad).toFixed(2) + " s";
  range.oninput = () => { out.textContent = (+range.value).toFixed(2) + " s"; };
  range.onchange = () => { SET.line_pad = +range.value; saveSettings(); };
  sl.append(range, out);
  how.append(row("Extra quiet around a line", "A little silence before and after each muted line.", sl));
  box.append(how);

  const file = el("section", "card"); file.append(el("h3", "", "Saved movie"));
  file.append(row("File type", "MKV plays in VLC, IINA, Infuse, Plex and most TVs. MP4 also plays in QuickTime.",
    seg([["MKV", "mkv"], ["MP4", "mp4"]], SET.format, (v) => { SET.format = v; saveSettings(); })));
  file.append(row("Also keep the movie’s own subtitle tracks", "They aren’t cleaned, so swear words show in them.",
    switchCtl(SET.keep_original_subs, (v) => { SET.keep_original_subs = v; saveSettings(); })));
  box.append(file);

  const reset = el("p", "reset-line"), rb = el("button", "link", "Reset everything to the starting settings");
  rb.onclick = () => { SET = C.cleanSettings({}); saveSettings(); drawSettings(); };
  reset.append(rb); box.append(reset);
}

function openSettings() { wordsOpen = false; drawSettings(); $("#settings").hidden = false; document.body.classList.add("in-settings"); scrollTo(0, 0); }
function closeSettings() { $("#settings").hidden = true; document.body.classList.remove("in-settings"); }

let toastTimer;
function toast(msg, bad) {
  const t = $("#toast"); t.textContent = msg; t.className = "toast show" + (bad ? " bad" : "");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.className = "toast"; }, 2600);
}

// ---- picking and dropping files -----------------------------------------------------
async function fromDrop(dt) {
  const entries = [...dt.items].map((i) => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
  if (!entries.length) return [...dt.files].map((f) => ({ file: f, path: f.name }));
  const out = [];
  async function walk(entry, prefix) {
    if (entry.isFile) { const f = await new Promise((res, rej) => entry.file(res, rej)); out.push({ file: f, path: prefix + f.name }); }
    else if (entry.isDirectory) {
      const reader = entry.createReader(); let batch;
      do { batch = await new Promise((res, rej) => reader.readEntries(res, rej)); for (const e of batch) await walk(e, prefix + entry.name + "/"); } while (batch.length);
    }
  }
  for (const e of entries) await walk(e, "");
  return out;
}

$("#picker").onchange = (e) => { const items = [...e.target.files].map((f) => ({ file: f, path: f.name })); e.target.value = ""; if (items.length) addFiles(items); };
$("#subPicker").onchange = (e) => { const f = e.target.files[0]; e.target.value = ""; if (f && job && job.status === "choose") addSubFile({ file: f, path: f.name }); };
$("#choose").onclick = () => $("#picker").click();
$("#gear").onclick = openSettings;
let depth = 0;
addEventListener("dragenter", (e) => { e.preventDefault(); depth++; document.body.classList.add("dragging"); });
addEventListener("dragleave", () => { if (--depth <= 0) { depth = 0; document.body.classList.remove("dragging"); } });
addEventListener("dragover", (e) => e.preventDefault());
addEventListener("drop", async (e) => { e.preventDefault(); depth = 0; document.body.classList.remove("dragging"); addFiles(await fromDrop(e.dataTransfer)); });
addEventListener("beforeunload", (e) => { if (job && ["scanning", "saving", "review"].includes(job.status)) { e.preventDefault(); e.returnValue = ""; } });

if (typeof WebAssembly !== "object") $("#nosupport").hidden = false;
// For checking the app works (not used by the page itself).
window.CleanCut = { addFiles, get job() { return job; }, start, cancel };
