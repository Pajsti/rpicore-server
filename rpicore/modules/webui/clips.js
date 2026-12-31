/* Camera recordings in the browser. The camera saves its JPEG pictures as they are (MJPEG in Matroska), which no
   browser plays, so the pictures are taken out of the file here, while it is still being downloaded.

   Only the logic, nothing here touches the page: the dashboard loads it, its workers load it once more and the tests
   run it in Node. The rules are the same as in the Android app (CamFiles, MkvMjpegReader, ClipFile, ClipQueue,
   PlayOrder, MotionMap), so change both. */
var RpiClips = (function () {
  'use strict';

  // ── time of the Pi ──────────────────────────────────────────────────────────

  /** The time zone of the Pi: its name, or at least the offset in seconds. Without both the one of this device. */
  function zone(tz, offset) {
    var f = null, known = new Map();
    var make = function (z) {
      return new Intl.DateTimeFormat('en-US', { timeZone: z, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric' });
    };
    try { f = tz ? make(tz) : offset == null ? make(undefined) : null; } catch (e) { if (offset == null) f = make(undefined); }
    /** how much the clock on the wall is ahead of UTC (ms); it changes only at a quarter of an hour */
    function off(ms) {
      if (!f) return offset * 1000;
      var q = Math.floor(ms / 9e5), o = known.get(q);
      if (o === undefined) {
        var p = {};
        f.formatToParts(q * 9e5).forEach(function (x) { p[x.type] = +x.value; });
        o = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - q * 9e5;
        known.set(q, o);
      }
      return o;
    }
    /** time on the wall → moment; an hour that comes twice means the first one */
    function at(y, mo, d, h, mi, s) {
      var w = Date.UTC(y, mo - 1, d, h || 0, mi || 0, s || 0), o = off(w - 864e5);
      return off(w - o) === o ? w - o : w - off(w - o);
    }
    /** a Date whose getUTC… methods give the time on the wall */
    function wall(ms) { return new Date(ms + off(ms)); }
    var two = function (n) { return String(n).padStart(2, '0'); };
    return {
      at: at, wall: wall,
      day: function (ms) { var w = wall(ms); return w.getUTCFullYear() + '-' + two(w.getUTCMonth() + 1) + '-' + two(w.getUTCDate()); },
      /** first and last moment of the day; it has 23 or 25 hours when the clock changes */
      range: function (day) { var p = day.split('-').map(Number); return [at(p[0], p[1], p[2]), at(p[0], p[1], p[2] + 1)]; },
      hm: function (ms) { var w = wall(ms); return w.getUTCHours() + ':' + two(w.getUTCMinutes()); },
      hms: function (ms) { var w = wall(ms); return w.getUTCHours() + ':' + two(w.getUTCMinutes()) + ':' + two(w.getUTCSeconds()); }
    };
  }

  /** marks on the line of a day every *step* minutes; whole hours are always whole on the clock */
  function ticks(z, day, step, from, to) {
    var r = z.range(day), p = day.split('-').map(Number), out = [], t;
    if (step >= 60) { for (var h = 0; h < 24; h += step / 60) out.push(z.at(p[0], p[1], p[2], h)); out.push(r[1]); }
    else for (t = r[0] + Math.floor((from - r[0]) / (step * 6e4)) * step * 6e4; t <= to; t += step * 6e4) out.push(t);
    return out.filter(function (x, i) { return x >= from && x <= to && out.indexOf(x) === i; });
  }

  // ── files ───────────────────────────────────────────────────────────────────

  var NAME = /^(clip|rec|manual|snap)_(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d)(?:_pre(\d{1,3}))?/, PRE_S = 15;

  /** Files of the camera → what is on the line of the day, from the oldest. The start is in the name, the end is the
      time of the file. A clip is named after the motion and its picture starts *pre* seconds before that. */
  function parse(files, z) {
    var out = [];
    files.forEach(function (f) {
      var m = NAME.exec(f.name);
      if (!m || f.name.indexOf('.tmp') >= 0) return;
      if (+m[3] < 1 || +m[3] > 12 || +m[4] < 1 || +m[4] > 31 || +m[5] > 23 || +m[6] > 59 || +m[7] > 59) return;
      var at = z.at(+m[2], +m[3], +m[4], +m[5], +m[6], +m[7]), video = m[1] !== 'snap';
      var end = f.mtime == null ? at + 3e4 : Math.round(f.mtime * 1000);
      out.push({ name: f.name, path: f.path, kind: m[1], video: video, at: at,
        start: m[1] === 'clip' ? at - (m[8] === undefined ? PRE_S : +m[8]) * 1000 : at,
        end: video ? Math.min(Math.max(end, at + 1000), at + 3 * 36e5) : at, size: f.size || 0, sizeStr: f.size_str || '' });
    });
    return out.sort(function (a, b) { return a.start - b.start; });
  }

  /** the snapshot taken when the recording started */
  function snapFor(v, items) {
    return items.find(function (s) { return !s.video && s.at >= v.at - 2000 && s.at <= v.end; }) || null;
  }

  function distance(it, ms) { return ms >= it.start && ms <= it.end ? 0 : Math.min(Math.abs(it.start - ms), Math.abs(it.end - ms)); }

  /** what a click at *ms* on the line means; *tol* = how far from it may be */
  function pick(items, ms, tol) {
    var best = function (l) { return l.reduce(function (a, b) { return a && distance(a, ms) <= distance(b, ms) ? a : b; }, null); };
    return best(items.filter(function (i) { return i.video && ms >= i.start - tol && ms <= i.end + tol; }))
      || best(items.filter(function (i) { return Math.abs(i.start - ms) < tol; }));
  }

  /** Which way the recordings go on by themselves: whoever goes to an older one twice in a row gets older ones, after
      two newer ones newer again. */
  function step(order, back) { return { back: order.last === back ? back : order.back, last: back }; }

  /** Can a clip that is still being downloaded play from *pos* without stopping again? *loaded* = how far it is here,
      *loading* = how long it has been coming (all ms). What plays goes on as long as there is something to play. */
  function enough(pos, loaded, dur, loading, playing) {
    var ahead = loaded - pos;
    if (playing) return ahead > 200;
    if (ahead < 700) return false;
    return (dur - loaded) / (loaded / Math.max(1, loading)) <= (dur - pos) * 0.9;
  }

  // ── Matroska ────────────────────────────────────────────────────────────────

  var MASTER = new Set([0x18538067, 0x1F43B675, 0x1654AE6B, 0xA0, 0x1549A966]);       // segment, cluster, tracks, block group, info
  var END = 'rpicore-end';                                                              // CLIP_END in camera/saver.py

  /** Reads a file in pieces as they come: push(bytes). onFrame(time in ms, JPEG) and onSound(MP3) get copies. */
  function Mkv(onFrame, onSound) {
    var buf = new Uint8Array(1 << 18), a = 0, b = 0, skip = 0;
    var scale = 1e6, video = null, audio = null, num = null, codec = null, cluster = 0, me = this;
    me.dur = 0; me.last = 0; me.hasMp3 = false; me.otherAudio = false; me.bad = false;
    me.ended = false;                                                                   // the server says that it is all

    function vint(i, keep) {                       // [value, bytes], null = not here yet
      if (i >= b) return null;
      var n = Math.clz32(buf[i]) - 23;
      if (n < 1 || n > 8) throw new Error('damaged');
      if (i + n > b) return null;
      var v = keep ? buf[i] : buf[i] & (0xFF >> n);
      for (var k = 1; k < n; k++) v = v * 256 + buf[i + k];
      return [v, n];
    }
    function uint(i, n) { var v = 0; while (n--) v = v * 256 + buf[i++]; return v; }
    function track() {
      if (num == null || codec == null) return;
      if (codec === 'V_MJPEG') { if (video == null) video = num; }
      else if (codec === 'A_MPEG/L3') { if (audio == null) { audio = num; me.hasMp3 = true; } }
      else if (codec.slice(0, 2) === 'A_') me.otherAudio = true;
    }
    function text(i, n) { return String.fromCharCode.apply(null, buf.subarray(i, i + n)); }

    function one() {                               // one element; false = more bytes are needed
      var id = vint(a, true);
      if (!id) return false;
      if (id[1] > 4) throw new Error('damaged');
      var size = vint(a + id[1]);
      if (!size) return false;
      var i = a + id[1] + size[1], n = size[0], v;
      if (MASTER.has(id[0])) { a = i; return true; }
      if (id[0] === 0xAE) { num = codec = null; a = i; return true; }
      if (n === Math.pow(2, 7 * size[1]) - 1) { a = i; return true; }                    // unknown length
      var block = id[0] === 0xA3 || id[0] === 0xA1;
      if (!block && !(n < 64 && [0x2AD7B1, 0x4489, 0xD7, 0x86, 0xE7, 0xEC].indexOf(id[0]) >= 0)) { a = i; skip = n; return true; }
      if (n > 1 << 26) throw new Error('damaged');
      if (i + n > b) return false;
      if (block) {
        v = vint(i);
        var at = i + v[1], lacing = buf[at + 2] & 6, from = at + 3, to = i + n;
        if (from > to) throw new Error('damaged');
        var t = Math.floor((cluster + ((buf[at] << 8 | buf[at + 1]) << 16 >> 16)) * scale / 1e6);
        me.last = Math.max(me.last, t);
        if (v[0] === video) onFrame(t, buf.slice(from, to));
        else if (v[0] === audio && !lacing) onSound(buf.slice(from, to));
      }
      else if (id[0] === 0x2AD7B1) scale = uint(i, n);
      else if (id[0] === 0x4489) {
        v = new DataView(buf.buffer, i, n);
        me.dur = Math.floor((n === 4 ? v.getFloat32(0) : n === 8 ? v.getFloat64(0) : 0) * scale / 1e6);
      }
      else if (id[0] === 0xD7) { num = uint(i, n); track(); }
      else if (id[0] === 0x86) { codec = text(i, n).replace(/\0+$/, ''); track(); }
      else if (id[0] === 0xE7) cluster = uint(i, n);
      else if (id[0] === 0xEC) me.ended = text(i, n) === END;
      a = i + n;
      return true;
    }

    /** the file ends in the middle of something */
    me.cut = function () { return me.bad || skip > 0 || b > a; };

    me.push = function (data) {
      if (me.bad) return;
      if (skip) { var s = Math.min(skip, data.length); skip -= s; data = data.subarray(s); }
      if (!data.length) return;
      if (b + data.length > buf.length) {
        var need = b - a + data.length, to = need > buf.length ? new Uint8Array(Math.max(need, buf.length * 2)) : buf;
        to.set(buf.subarray(a, b)); buf = to; b -= a; a = 0;
      }
      buf.set(data, b); b += data.length;
      try {
        while (one()) if (skip) { var k = Math.min(skip, b - a); a += k; skip -= k; }
      } catch (e) { me.bad = true; buf = new Uint8Array(0); }                            // what was read can still be played
    };
  }

  // ── one recording ───────────────────────────────────────────────────────────

  var SEAL = 4 << 20;                              // so many bytes of pictures are kept in memory before they go to a Blob

  /** A recording that is being downloaded, or is here already. Long ones don't stay in the memory of the page: a
      browser keeps big Blobs on the disk. */
  function Clip(item) {
    var c = this, raw = [], open = 0, openBytes = 0, scale = 1, since = 0;
    c.item = item; c.n = 0; c.dur = 0; c.done = false; c.error = null; c.bytes = 0; c.low = false;
    c.hasMp3 = c.otherAudio = false; c.sound = []; c.soundBytes = 0;
    var pics = [];
    var mkv;
    function seal() {
      var all = new Blob(pics.slice(open)), at = 0;
      for (; open < pics.length; open++) { var n = pics[open].length; pics[open] = all.slice(at, at += n, 'image/jpeg'); }
      openBytes = 0;
    }
    function tell() { c.hasMp3 = mkv.hasMp3; c.otherAudio = mkv.otherAudio; if (!c.dur) c.dur = mkv.dur; }
    /** from the start again, nothing has come yet */
    c.begin = function () {
      mkv = new Mkv(function (t, jpeg) {
        tell(); raw.push(t); pics.push(jpeg); openBytes += jpeg.length;
        c.n = raw.length;
        if (openBytes > SEAL) seal();
      }, function (mp3) { tell(); c.sound.push(mp3); c.soundBytes += mp3.length; });
      since = 0;
    };
    c.push = function (data) { if (!since) since = Date.now(); c.bytes += data.length; mkv.push(data); };
    c.ended = function () { return mkv.ended; };
    c.finish = function (error) {
      if (c.done) return;
      tell();
      var span = c.n ? raw[c.n - 1] : 0, avg = c.n > 1 ? span / (c.n - 1) : 0;
      if (error || mkv.cut()) { c.error = error || null; c.dur = Math.max(span + avg, mkv.last); }    // only what is here
      else {
        c.dur = mkv.dur || Math.max(mkv.last, span + avg);
        // old clips have the picture too fast (saved at another rate than it was taken), the sound knows the real length
        if (span > 0 && span + avg < c.dur * 0.9) scale = c.dur / (span + avg);
      }
      c.done = true;
    };
    c.begin();
    c.time = function (i) { return raw[i] * scale; };
    c.pic = function (i) { return pics[i]; };
    /** up to where it can be played */
    c.loaded = function () { return c.n ? c.time(c.n - 1) : 0; };
    c.loading = function () { return since ? Date.now() - since : 0; };
    /** the picture that is seen at *ms* */
    c.indexAt = function (ms) {
      var lo = 0, hi = c.n - 1;
      while (lo < hi) { var m = (lo + hi + 1) >> 1; if (c.time(m) <= ms) lo = m; else hi = m - 1; }
      return Math.max(0, lo);
    };
  }

  /** Downloads one recording at a time: first the one that is watched, then those that will probably be watched next.
      What nobody needs any more ends at once. load(clip, signal, watched) downloads one into its Clip, or throws.
      *keep* = how many bytes of finished recordings are kept. */
  function Queue(load, keep) {
    var q = this, have = new Map(), active = null, watched = null, next = [], failed = new Set();
    var key = function (it) { return it.path + '|' + it.size; };
    function stop() { if (active) { var a = active; active = null; a.ctl.abort(); } }
    function start(it) {
      var a = active = { key: key(it), clip: new Clip(it), ctl: new AbortController() };
      load(a.clip, a.ctl.signal, function () { return watched === a.key; }).then(function () { a.clip.finish(); }, function (e) { a.clip.finish(e); }).then(function () {
        if (active !== a) return;                   // cancelled meanwhile
        active = null;
        if (a.clip.error) failed.add(a.key); else { have.set(a.key, a.clip); tidy(); }
        follow();
      });
      return a.clip;
    }
    function tidy() {
      var sum = 0;
      have.forEach(function (c) { sum += c.bytes; });
      have.forEach(function (c, k) { if (sum > keep && k !== watched) { have.delete(k); sum -= c.bytes; } });       // the longest unused first
    }
    function follow() {
      if (active && (active.key === watched || next.some(function (i) { return key(i) === active.key; }))) return;
      stop();
      if (watched == null || failed.has(watched)) return;
      var it = next.find(function (i) { return !failed.has(key(i)) && !have.has(key(i)); });
      if (it) start(it);
    }
    /** the recording for watching; it can be played right away, the rest comes */
    q.open = function (it) {
      var k = watched = key(it), c = have.get(k);
      failed.clear();
      if (c) { have.delete(k); have.set(k, c); return c; }
      if (active && active.key === k) return active.clip;
      stop();
      return start(it);
    };
    /** what to get ready when the watched one is whole, in this order */
    q.then = function (items) { next = items; follow(); };
    q.close = function (all) { watched = null; next = []; stop(); if (all) have.clear(); };
    q.forget = function (it) { have.delete(key(it)); };
  }

  // ── motion ──────────────────────────────────────────────────────────────────

  /* The same as the detector on the Pi (camera/zones.py): the picture made into a small grid is compared with the one
     half a second older. It is counted here and drawn over the picture, so it works for old recordings too. */
  var W = 80, BACK_MS = 450, JOIN = 2, HOLD_MS = 700;

  function gridHeight(w, h) { return Math.max(8, Math.round(W * h / Math.max(1, w))); }

  /** RGBA picture → average brightness in the grid W × gh */
  function luma(px, w, h, gh) {
    var out = new Uint8Array(W * gh);
    for (var i = 0; i < out.length; i++) {
      var c = i % W, r = Math.floor(i / W), x0 = Math.floor(c * w / W), y0 = Math.floor(r * h / gh);
      var x1 = Math.max(x0 + 1, Math.floor((c + 1) * w / W)), y1 = Math.max(y0 + 1, Math.floor((r + 1) * h / gh)), sum = 0;
      for (var y = y0; y < y1; y++) for (var p = (y * w + x0) * 4, e = p + (x1 - x0) * 4; p < e; p += 4) sum += 299 * px[p] + 587 * px[p + 1] + 114 * px[p + 2];
      out[i] = sum / ((x1 - x0) * (y1 - y0) * 1000);
    }
    return out;
  }

  /** Where the date and time are in the picture w × h: [first column, last, first row, last], or null. The Pi looks for
      motion without them, here the running seconds would be shown. The place is given by camera/stamp.py. */
  function stamp(g, gh, w, h) {
    // recordings of 29 Dec 2026 have a strip over the whole width: black on the right, bright digits on the left
    var strip = 0, x, y;
    var black = function (r) { for (var i = W * 3 / 4; i < W; i++) if (g[(gh - r) * W + i] > 24) return false; return true; };
    while (strip < Math.floor(gh / 10) && black(strip + 1)) strip++;
    for (y = gh - strip; y < gh; y++) for (x = 0; x < W / 4; x++) if (g[y * W + x] >= 50) return [0, W - 1, gh - strip - 1, gh - 1];
    var k = w >= 1000 ? 2 : 1, bottom = h - 16 * k, top = Math.floor(bottom / 16) * 16 - (k === 1 ? 32 : 48);    // blocks can be 16 px high
    if (top < 0 || 272 * k > w) return null;
    // digits in the middle of the height, a black gap between the date and the time
    var cell = function (px) { return g[Math.floor((bottom - 12 * k) * gh / h) * W + Math.floor(px * k * W / w)]; };
    var bright = 0;
    for (x = 0; x < 19; x++) if (cell(28 + 12 * x) >= 50) bright++;
    if (cell(148) > 45 || bright < 9) return null;
    return [Math.floor(16 * k * W / w), Math.floor((256 * k * W - 1) / w), Math.floor(top * gh / h), Math.floor((bottom * gh - 1) / h)];
  }

  function inside(x, y, p) {
    var hit = false, a = p[p.length - 1];
    p.forEach(function (b) {
      if ((a[1] > y) !== (b[1] > y) && x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]) hit = !hit;
      a = b;
    });
    return hit;
  }

  /** which cells are watched (1/0); *cut* = the place with the date and time */
  function mask(zones, gh, cut) {
    var z = (zones || []).filter(function (q) { return q && Array.isArray(q.points) && q.points.length > 2; });
    var watch = z.filter(function (q) { return q.mode !== 'ignore'; }), ignore = z.filter(function (q) { return q.mode === 'ignore'; });
    return Uint8Array.from({ length: W * gh }, function (_, i) {
      var c = i % W, r = Math.floor(i / W);
      if (cut && c >= cut[0] && c <= cut[1] && r >= cut[2] && r <= cut[3]) return 0;
      var hit = function (q) { return inside((c + .5) / W, (r + .5) / gh, q.points); };
      return (!watch.length || watch.some(hit)) && !ignore.some(hit) ? 1 : 0;
    });
  }

  /** the changed cells, or null when there are so few that the Pi wouldn't call it motion */
  function changed(cur, ref, m, sensitivity) {
    var s = Math.min(100, Math.max(1, sensitivity)), i, watched = 0, out = [], diff = [];
    for (i = 0; i < cur.length; i += 7) diff.push(cur[i] - ref[i]);
    var mid = diff.sort(function (a, b) { return a - b; })[diff.length >> 1];           // the whole picture got brighter: not motion
    var limit = 6 + (100 - s) * 0.25;
    for (i = 0; i < cur.length; i++) {
      if (!m[i]) continue;
      watched++;
      // an overexposed place may have darkened to anything
      if (!(mid < 0 && ref[i] >= 250) && Math.abs(cur[i] - Math.min(255, Math.max(0, ref[i] + mid))) > limit) out.push(i);
    }
    return out.length >= Math.max(3, Math.floor(watched * (100 - s) * 0.0003)) ? out : null;
  }

  /** frames around places that hold together: [left, top, right, bottom] in cells; no lone dots, no almost empty frames */
  function boxes(cells, gh) {
    var left = new Set(cells), out = [];
    while (left.size) {
      var first = left.values().next().value, todo = [first], n = 0, l = W, t = gh, r = 0, b = 0;
      left.delete(first);
      while (todo.length) {
        var i = todo.pop(), x = i % W, y = Math.floor(i / W);
        n++; l = Math.min(l, x); r = Math.max(r, x); t = Math.min(t, y); b = Math.max(b, y);
        for (var yy = Math.max(0, y - JOIN); yy <= Math.min(gh - 1, y + JOIN); yy++)
          for (var xx = Math.max(0, x - JOIN); xx <= Math.min(W - 1, x + JOIN); xx++) if (left.delete(yy * W + xx)) todo.push(yy * W + xx);
      }
      if (n >= 3 && n * 4 >= (r - l + 1) * (b - t + 1)) out.push([l, t, r + 1, b + 1]);
    }
    return out;
  }

  /** compares pictures that follow each other, each with the last one that is at least BACK_MS older */
  function Scan(m, gh, sensitivity) {
    var past = [];
    this.next = function (ms, g) {
      while (past.length > 1 && past[1][0] <= ms - BACK_MS) past.shift();
      var ref = past.length && past[0][0] <= ms - BACK_MS ? past[0][1] : null;
      past.push([ms, g]);
      var c = ref && changed(g, ref, m, sensitivity);
      return c ? { cells: c, gh: gh, boxes: boxes(c, gh) } : null;
    };
  }

  var MAX_CHECKS = 4000, BATCH = 8, AHEAD_MS = 3000;

  /** Looks for motion in a Clip that may still be coming. When it's played elsewhere (watching() = number of the
      picture), it goes on there first. grid(picture) → {g, gh, stamp} or null; report(what is new, how many pictures are
      done); go() = false ends it. */
  async function findMotion(clip, setup, watching, grid, report, go) {
    var done = [], count = 0, m = null, scan = null, from = 0, i = 0, last = null, k;
    while (go()) {
      var all = clip.done, size = clip.n, w = watching();                              // first *done*, then the number
      var elsewhere = w < size && !done[w] && (w < from || i < w && clip.time(w) - clip.time(i) > AHEAD_MS);
      if (elsewhere || i >= size || i >= from && done[i]) {
        var next = elsewhere ? w : 0;
        while (done[next]) next++;
        if (next >= size) { if (all) return; await new Promise(function (r) { setTimeout(r, 50); }); continue; }
        if (next !== i) {
          from = next; i = next; scan = null; last = null;
          while (i > 0 && clip.time(i) > clip.time(from) - BACK_MS) i--;               // the first ones need something to compare with
        }
      }
      var gap = clip.dur / MAX_CHECKS, batch = [];
      while (i < size && batch.length < BATCH && (i < from || !done[i])) {
        var t = clip.time(i);
        if (last === null || t - last >= gap) { batch.push(i); last = t; }
        i++;
      }
      var grids = await Promise.all(batch.map(function (j) { return grid(clip.pic(j)); }));
      if (!go()) return;
      var found = [];
      batch.forEach(function (j, n) {
        var g = grids[n];
        if (!g) return;
        m = m || mask(setup.zones, g.gh, g.stamp);
        scan = scan || new Scan(m, g.gh, setup.sensitivity);
        var hit = scan.next(clip.time(j), g.g);
        if (hit && j >= from) found.push([j, hit]);
      });
      for (k = from; k < i; k++) if (!done[k]) { done[k] = true; count++; }
      report(found, count);
    }
  }

  /** what was found so far */
  function Moves(clip) {
    var by = new Map(), me = this;
    me.frames = []; me.part = 0;                   // part = how much of the recording is searched, 1 = all
    me.add = function (found, count) {
      found.forEach(function (f) { by.set(f[0], f[1]); });
      if (found.length) me.frames = Array.from(by.keys()).sort(function (a, b) { return a - b; });
      me.part = Math.min(.99, count / Math.max(1, clip.n) * (clip.done || !clip.dur ? 1 : Math.min(1, clip.loaded() / clip.dur)));
    };
    /** motion in the picture; the last one stays for a while so that it doesn't blink */
    me.at = function (i) {
      var f = me.frames, lo = 0, hi = f.length;
      while (lo < hi) { var mid = (lo + hi) >> 1; if (f[mid] <= i) lo = mid + 1; else hi = mid; }
      return lo && clip.time(f[lo - 1]) >= clip.time(i) - HOLD_MS ? by.get(f[lo - 1]) : null;
    };
  }

  /** picture (bytes or Blob) → grid; canvas(w, h) gives a canvas to draw on */
  async function gridOf(pic, canvas) {
    var bmp;
    try { bmp = await createImageBitmap(pic instanceof Blob ? pic : new Blob([pic])); } catch (e) { return null; }      // a damaged picture
    var w = bmp.width, h = bmp.height, gh = gridHeight(w, h), x = canvas(w, h).getContext('2d', { willReadFrequently: true });
    x.drawImage(bmp, 0, 0); bmp.close();
    var g = luma(x.getImageData(0, 0, w, h).data, w, h, gh);
    return { g: g, gh: gh, stamp: stamp(g, gh, w, h) };
  }

  /** the other side of a worker: {id, pic} → {id, grid} */
  function work(self) {
    var c = null;
    self.onmessage = function (e) {
      gridOf(e.data.pic, function (w, h) { return c && c.width === w && c.height === h ? c : c = new OffscreenCanvas(w, h); })
        .catch(function () { return null; }).then(function (g) { self.postMessage({ id: e.data.id, grid: g }); });
    };
  }

  return { zone: zone, ticks: ticks, parse: parse, snapFor: snapFor, pick: pick, step: step, enough: enough, Mkv: Mkv, Clip: Clip, Queue: Queue,
    W: W, gridHeight: gridHeight, luma: luma, stamp: stamp, mask: mask, changed: changed, boxes: boxes, Scan: Scan, findMotion: findMotion, Moves: Moves, gridOf: gridOf, work: work };
})();
if (typeof module !== 'undefined') module.exports = RpiClips;
