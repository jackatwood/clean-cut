// Picture subtitles (Blu-ray PGS and DVD VobSub): unpack each picture and its times.
// ffmpeg copies the track out as raw bytes plus a list of packets (time and size);
// this file turns those into events: { start, end, w, h, draw(gray) } where draw
// paints black text on white into a Uint8Array, ready for the text reader.

// framecrc lines: "stream, dts, pts, duration, size, crc"
export function parsePackets(crcText) {
  let tb = 1 / 1000;
  const out = [];
  for (const line of crcText.split("\n")) {
    const m = /^#tb 0: (\d+)\/(\d+)/.exec(line);
    if (m) { tb = +m[1] / +m[2]; continue; }
    if (!line || line[0] === "#") continue;
    const p = line.split(",").map((s) => s.trim());
    if (p.length < 5) continue;
    const pts = +p[2], dur = +p[3], size = +p[4];
    out.push({ t: pts * tb, dur: dur > 0 && dur < 4e9 ? dur * tb : 0, size });
  }
  return out;
}

export function splitPackets(bytes, packets) {
  let at = 0;
  return packets.map((p) => { const d = bytes.subarray(at, at + p.size); at += p.size; return { ...p, data: d }; });
}

// ---- Blu-ray (PGS) ---------------------------------------------------------------
function* pgsSegments(d) {
  let i = 0;
  while (i + 3 <= d.length) {
    if (d[i] === 0x50 && d[i + 1] === 0x47 && i + 13 <= d.length) i += 10;   // "PG" header in .sup / m2ts
    const type = d[i], len = (d[i + 1] << 8) | d[i + 2];
    if (i + 3 + len > d.length) break;
    yield [type, d.subarray(i + 3, i + 3 + len)];
    i += 3 + len;
  }
}

function pgsRle(data, w, h, out, ow, ox, oy, lum) {
  let i = 0, x = 0, y = 0;
  const put = (c, n) => {
    const v = lum[c];
    if (v !== 255) { const row = (oy + y) * ow + ox; for (let k = 0; k < n && x + k < w; k++) out[row + x + k] = v; }
    x += n;
  };
  while (i < data.length && y < h) {
    const b = data[i++];
    if (b) { put(b, 1); continue; }
    const b2 = data[i++];
    if (b2 === 0) { x = 0; y++; continue; }
    const kind = b2 & 0xc0;
    let n = b2 & 0x3f;
    if (kind & 0x40) n = (n << 8) | data[i++];
    const c = kind & 0x80 ? data[i++] : 0;
    put(c, n);
  }
}

// lum[c]: what each palette colour becomes on paper. The picture is laid on black, so
// dark outlines vanish into the background and bright letters stay; then it's flipped
// to black ink on white, which the text reader likes best.
function pgsLum(pal) {
  const lum = new Uint8Array(256).fill(255);
  for (const [id, [y, a]] of pal) lum[id] = 255 - Math.round(Math.max(0, Math.min(255, (y - 16) * 255 / 219)) * a / 255);
  return lum;
}

export function pgsEvents(packets) {
  const palettes = new Map(), objects = new Map(), events = [];
  let pcs = null, open = null;
  for (const pk of packets) {
    for (const [type, s] of pgsSegments(pk.data)) {
      if (type === 0x14) {   // palette
        const id = s[0];
        const pal = palettes.get(id) || new Map();
        for (let i = 2; i + 5 <= s.length; i += 5) pal.set(s[i], [s[i + 1], s[i + 4]]);
        palettes.set(id, pal);
      } else if (type === 0x15) {   // picture (may come in pieces)
        const id = (s[0] << 8) | s[1], flag = s[3];
        if (flag & 0x80) objects.set(id, { w: (s[7] << 8) | s[8], h: (s[9] << 8) | s[10], parts: [s.slice(11)] });
        else { const o = objects.get(id); if (o) o.parts.push(s.slice(4)); }
      } else if (type === 0x16) {   // what to show
        const n = s[10], list = [];
        let i = 11;
        for (let k = 0; k < n && i + 8 <= s.length; k++) {
          const crop = s[i + 3] & 0x80;
          list.push({ id: (s[i] << 8) | s[i + 1], x: (s[i + 4] << 8) | s[i + 5], y: (s[i + 6] << 8) | s[i + 7] });
          i += crop ? 16 : 8;
        }
        pcs = { pal: s[9], list, t: pk.t };
      } else if (type === 0x80 && pcs) {   // end of this display set
        if (open) { open.end = pcs.t; open = null; }
        if (pcs.list.length) {
          const pal = palettes.get(pcs.pal);
          const objs = pcs.list.map((o) => { const ob = objects.get(o.id); return ob && { ...o, w: ob.w, h: ob.h, data: concat(ob.parts) }; }).filter(Boolean);
          if (pal && objs.length) { open = pgsEvent(pcs.t, objs, pgsLum(pal)); events.push(open); }
        }
        pcs = null;
      }
    }
  }
  if (open) open.end = open.start + 4;
  return events.filter((e) => e.end > e.start);
}

function pgsEvent(start, objs, lum) {
  const x0 = Math.min(...objs.map((o) => o.x)), y0 = Math.min(...objs.map((o) => o.y));
  const w = Math.max(...objs.map((o) => o.x + o.w)) - x0, h = Math.max(...objs.map((o) => o.y + o.h)) - y0;
  return { start, end: 0, w, h, key: keyOf(objs.map((o) => o.data), lum),
    draw(out) { for (const o of objs) pgsRle(o.data, o.w, o.h, out, w, o.x - x0, o.y - y0, lum); } };
}

// ---- DVD (VobSub) ---------------------------------------------------------------
// palette: 16 RGB colours from the track's header ("palette: 000000, ...").
export function dvdPalette(headerText) {
  const m = /palette:\s*([0-9a-f]{6}(?:\s*,\s*[0-9a-f]{6}){15})/i.exec(headerText || "");
  if (!m) return null;
  return m[1].split(",").map((h) => { const v = parseInt(h.trim(), 16); return 0.299 * (v >> 16) + 0.587 * (v >> 8 & 255) + 0.114 * (v & 255); });
}

export function dvdEvents(packets, palette) {
  const events = [];
  packets.forEach((pk, n) => {
    const d = pk.data;
    if (d.length < 4) return;
    const size = (d[0] << 8) | d[1], ctrl = (d[2] << 8) | d[3];
    if (size > d.length || ctrl >= size) return;
    let colors = [0, 1, 2, 3], alpha = [0, 15, 15, 15], x1 = 0, x2 = -1, y1 = 0, y2 = -1, off1 = 4, off2 = 4;
    let on = null, off = null, at = ctrl, guard = 0;
    while (at + 4 <= size && guard++ < 64) {
      const raw = (d[at] << 8) | d[at + 1], next = (d[at + 2] << 8) | d[at + 3];
      const delay = raw === 0xffff ? null : raw * 1024 / 90000;   // 0xffff means "not set"
      let i = at + 4;
      loop: while (i < size) {
        switch (d[i++]) {
          case 0x00: case 0x01: if (on == null) on = delay || 0; break;
          case 0x02: if (delay != null) off = delay; break;
          case 0x03: colors = [d[i + 1] & 15, d[i + 1] >> 4, d[i] & 15, d[i] >> 4]; i += 2; break;
          case 0x04: alpha = [d[i + 1] & 15, d[i + 1] >> 4, d[i] & 15, d[i] >> 4]; i += 2; break;
          case 0x05: x1 = (d[i] << 4) | (d[i + 1] >> 4); x2 = ((d[i + 1] & 15) << 8) | d[i + 2];
            y1 = (d[i + 3] << 4) | (d[i + 4] >> 4); y2 = ((d[i + 4] & 15) << 8) | d[i + 5]; i += 6; break;
          case 0x06: off1 = (d[i] << 8) | d[i + 1]; off2 = (d[i + 2] << 8) | d[i + 3]; i += 4; break;
          case 0xff: break loop;
          default: break loop;
        }
      }
      if (next === at || next >= size) break;
      at = next;
    }
    const w = x2 - x1 + 1, h = y2 - y1 + 1;
    if (w <= 0 || h <= 0 || on == null) return;
    // paper value for each of the 4 colours: bright letters on black, flipped to black on white
    const lum = new Uint8Array(4);
    for (let k = 0; k < 4; k++) {
      const bright = palette ? palette[colors[k]] : [0, 255, 0, 128][k];
      lum[k] = 255 - Math.round(bright * alpha[k] / 15);
    }
    const start = pk.t + on;
    let end = off != null && off > on ? pk.t + off : pk.dur ? pk.t + pk.dur : 0;
    events.push({ start, end, w, h, small: true, key: keyOf([d.subarray(4, ctrl)], lum),
      draw(out) { dvdRle(d, off1, off2, ctrl, w, h, out, lum); } });
  });
  events.forEach((e, k) => {   // no stop time: until the next one, at most 6 s (trimmed by text length later)
    if (!e.end) { e.end = k + 1 < events.length ? Math.min(events[k + 1].start, e.start + 6) : e.start + 4; e.guessedEnd = true; }
  });
  return events.filter((e) => e.end > e.start);
}

function dvdRle(d, off1, off2, limit, w, h, out, lum) {
  const pos = [off1 * 2, off2 * 2];   // in nibbles, one per field
  const nib = (f) => { const p = pos[f]++; const b = d[p >> 1]; return p & 1 ? b & 15 : b >> 4; };
  for (let y = 0; y < h; y++) {
    const f = y & 1;
    let x = 0;
    while (x < w && (pos[f] >> 1) < limit) {
      let v = nib(f);
      if (v < 0x4) { v = (v << 4) | nib(f); if (v < 0x10) { v = (v << 4) | nib(f); if (v < 0x40) v = (v << 4) | nib(f); } }
      let n = v >> 2;
      const c = v & 3;
      if (n === 0) n = w - x;
      const val = lum[c];
      if (val !== 255) for (let k = 0; k < n && x + k < w; k++) out[y * w + x + k] = val;
      x += n;
    }
    if (pos[f] & 1) pos[f]++;   // each line starts on a whole byte
  }
}

// ---- helpers ---------------------------------------------------------------------
function concat(parts) {
  if (parts.length === 1) return parts[0];
  const out = new Uint8Array(parts.reduce((s, p) => s + p.length, 0));
  let at = 0; for (const p of parts) { out.set(p, at); at += p.length; }
  return out;
}

// Same picture → same key, so a line repeated on screen is only read once.
function keyOf(datas, lum) {
  let h = 2166136261 >>> 0, n = 0;
  for (const d of datas) { n += d.length; for (let i = 0; i < d.length; i++) h = Math.imul(h ^ d[i], 16777619) >>> 0; }
  for (let i = 0; i < lum.length; i++) h = Math.imul(h ^ lum[i], 16777619) >>> 0;
  return h.toString(36) + ":" + n;
}

// Paints an event and trims it to the letters with a margin. Returns {w, h, gray} or null if blank.
export function paint(e, margin = 12) {
  const raw = new Uint8Array(e.w * e.h).fill(255);
  e.draw(raw);
  let x0 = e.w, y0 = e.h, x1 = -1, y1 = -1;
  for (let y = 0; y < e.h; y++) for (let x = 0; x < e.w; x++) if (raw[y * e.w + x] < 160) {
    if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y;
  }
  if (x1 < 0) return null;
  const w = x1 - x0 + 1 + margin * 2, h = y1 - y0 + 1 + margin * 2;
  const gray = new Uint8Array(w * h).fill(255);
  for (let y = y0; y <= y1; y++) gray.set(raw.subarray(y * e.w + x0, y * e.w + x1 + 1), (y - y0 + margin) * w + margin);
  return { w, h, gray, small: !!e.small };
}

// Common misreads in subtitle text.
export function tidyText(s) {
  return s.split("\n").map((l) => l
    .replace(/[|]/g, "I")
    .replace(/([a-z,]\s+)Is\b/g, "$1is")   // "|s" read mid-sentence is "is"
    .replace(/\bl(?=['’](?:m|ll|d|ve)\b)/g, "I")
    .replace(/(^|[\s"“-])l(?=\s|$|[,.!?])/g, "$1I")
    .replace(/(\b[a-z]+\s)1(?=[?!.,]|$)/g, "$1I")   // "slow 1?" is "slow I?"
    .replace(/(\w)\s+([?!,;:])/g, "$1$2")
    .replace(/\s+/g, " ").trim()).filter(Boolean).join("\n");
}
