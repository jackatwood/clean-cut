// Reading the words in picture subtitles, with Tesseract running inside the page.
import { paint, tidyText } from "./pictures.js";

let Tess = null, sched = null;

export function stopReader() {
  if (sched) { const s = sched; sched = null; s.terminate().catch(() => {}); }
}

async function startReader(n) {
  if (!Tess) Tess = (await import("./ocr/tesseract.esm.min.js")).default;
  const base = new URL("./ocr/", import.meta.url).href;
  const s = Tess.createScheduler();
  sched = s;
  await Promise.all(Array.from({ length: n }, async () => {
    const w = await Tess.createWorker("eng", 1, { workerPath: base + "worker.min.js", corePath: base + "core", langPath: base.replace(/\/$/, ""), gzip: true });
    await w.setParameters({ tessedit_pageseg_mode: "6", preserve_interword_spaces: "0" });
    if (sched !== s) { await w.terminate(); return; }
    s.addWorker(w);
  }));
  return s;
}

// A trimmed picture as a PNG the reader takes. Small (DVD-sized) letters are drawn three times as big.
async function toPng(im) {
  const scale = im.small || im.h < 90 ? 3 : 1;
  const src = new OffscreenCanvas(im.w, im.h), ctx = src.getContext("2d");
  const rgba = new ImageData(im.w, im.h);
  for (let i = 0, p = 0; i < im.gray.length; i++, p += 4) { const v = im.gray[i]; rgba.data[p] = rgba.data[p + 1] = rgba.data[p + 2] = v; rgba.data[p + 3] = 255; }
  ctx.putImageData(rgba, 0, 0);
  if (scale === 1) return src.convertToBlob({ type: "image/png" });
  const big = new OffscreenCanvas(im.w * scale, im.h * scale), bctx = big.getContext("2d");
  bctx.imageSmoothingQuality = "high";
  bctx.drawImage(src, 0, 0, big.width, big.height);
  return big.convertToBlob({ type: "image/png" });
}

// events from pictures.js → cues [start, end, text]. onProgress(done, total).
export async function readPictures(events, { onReady, onProgress, isCancelled }) {
  const cores = navigator.hardwareConcurrency || 4;
  const n = Math.max(1, Math.min(4, cores - 2));
  const s = await startReader(n);
  if (isCancelled()) throw new Error("cancelled");
  onReady && onReady();
  const byKey = new Map(), unique = [];
  for (const e of events) { if (!byKey.has(e.key)) { byKey.set(e.key, null); unique.push(e); } }
  let done = 0, next = 0;
  onProgress(0, unique.length);
  async function lane() {
    while (next < unique.length) {
      if (isCancelled() || sched !== s) throw new Error("cancelled");
      const e = unique[next++];
      const im = paint(e);
      let text = "";
      if (im) {
        const { data } = await s.addJob("recognize", await toPng(im));
        text = tidyText(data.text || "");
      }
      byKey.set(e.key, text);
      onProgress(++done, unique.length);
    }
  }
  await Promise.all(Array.from({ length: n * 2 }, lane));
  stopReader();
  const cues = [];
  events.forEach((e, k) => {
    const text = byKey.get(e.key);
    if (!text) return;
    let end = e.end;
    if (e.guessedEnd) end = Math.min(end, e.start + Math.max(1.5, Math.min(6, 0.8 + text.length * 0.065)));
    const last = cues[cues.length - 1];
    if (last && last[2] === text && e.start - last[1] < 0.25) last[1] = Math.max(last[1], end);   // same line shown again
    else cues.push([e.start, end, text]);
  });
  return cues;
}
