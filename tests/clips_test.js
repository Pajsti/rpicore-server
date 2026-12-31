// Tests of webui/clips.js, run by test_clips.py: node clips_test.js <folder with clip.mkv, clip_sound.mkv, low.mkv and motion.json>
const assert = require('node:assert'), fs = require('node:fs'), path = require('node:path');
const C = require('../rpicore/modules/webui/clips.js'), dir = process.argv[2];
const file = n => new Uint8Array(fs.readFileSync(path.join(dir, n))), sleep = ms => new Promise(r => setTimeout(r, ms));
const zone = C.zone('Europe/Prague'), H = 36e5;

const tests = {
  names_and_times() {
    const at = Date.UTC(2026, 10, 29, 16, 5, 20);                     // 17:05:20 in Prague
    const f = (name, mtime) => ({ name, path: '/r/' + name, size: 5, size_str: '5 B', mtime: mtime / 1000 });
    const l = C.parse([f('snap_20261129_170520.jpg', at), f('clip_20261129_170520.mkv', at + 15000), f('rec_20261129_100000.mkv', at),
      f('clip_20261129_180000_pre8.mkv', at + 4e6), f('foo.mkv', at), f('.clip_20261129_170520.tmp.mkv', at), f('clip_20261399_170520.mkv', at)], zone);
    assert.deepEqual(l.map(i => i.kind), ['rec', 'clip', 'snap', 'clip']);
    const [rec, clip, snap, short] = l;
    assert.equal(clip.at, at); assert.equal(clip.start, at - 15000); assert.equal(clip.end, at + 15000);
    assert.equal(short.at - short.start, 8000);
    assert.equal(rec.end, rec.start + 3 * H);                         // a wrong time of the file can't cover the whole day
    assert.equal(C.snapFor(clip, l), snap); assert.equal(C.snapFor(short, l), null);
    assert.equal(zone.hms(at), '17:05:20'); assert.equal(zone.day(at), '2026-11-29');
    assert.equal(C.pick(l, at + 1000, 0), clip); assert.equal(C.pick(l, at + 40000, 15000), null); assert.equal(C.pick(l, at + 40000, 30000), clip);
  },
  the_day_the_clock_changes() {
    const hours = d => { const [a, b] = zone.range(d); return (b - a) / H; };
    assert.deepEqual(['2026-10-24', '2026-10-25', '2027-03-28'].map(hours), [24, 25, 23]);
    for (const d of ['2026-10-25', '2027-03-28']) {
      const [a, b] = zone.range(d);
      assert.deepEqual(C.ticks(zone, d, 360, a, b).map(t => zone.wall(t).getUTCHours()), [0, 6, 12, 18, 0]);
    }
    const [a] = zone.range('2026-12-20');
    assert.deepEqual(C.ticks(zone, '2026-12-20', 30, a + 20 * 6e4, a + 95 * 6e4).map(t => (t - a) / 6e4), [30, 60, 90]);
    assert.equal(zone.at(2026, 10, 25, 2, 30, 0), Date.UTC(2026, 9, 25, 0, 30));      // comes twice: the first one
    assert.equal(C.zone('', 3600).hm(0), '1:00'); assert.equal(C.zone('No/Such', 7200).hm(0), '2:00');
  },
  direction_of_autoplay() {
    const go = s => [...s].reduce((o, c) => C.step(o, c === '<'), { back: false }).back;
    assert.deepEqual(['', '<', '<<', '<<>', '<<>>', '<><>'].map(go), [false, false, true, true, false, false]);
  },
  playing_while_it_comes() {
    assert(!C.enough(0, 500, 30000, 10, false)); assert(C.enough(0, 5000, 30000, 1000, false));
    assert(!C.enough(0, 5000, 30000, 6000, false)); assert(C.enough(0, 5000, 30000, 6000, true)); assert(!C.enough(4900, 5000, 30000, 6000, true));
  },
  reads_a_file_in_any_pieces() {
    for (const [name, sound] of [['clip.mkv', false], ['clip_sound.mkv', true]]) {
      const data = file(name);
      let first;
      for (const size of [data.length, 65536, 1000, 7]) {
        const c = new C.Clip({});
        for (let i = 0; i < data.length; i += size) c.push(data.subarray(i, i + size));
        c.finish();
        const pics = []; for (let i = 0; i < c.n; i++) pics.push(c.pic(i));
        assert.equal(c.n, 20); assert(Math.abs(c.dur - 2000) < 120, c.dur);
        assert(pics.every(p => p[0] === 0xFF && p[1] === 0xD8 && p[p.length - 2] === 0xFF && p[p.length - 1] === 0xD9));
        assert.equal(c.hasMp3, sound); assert.equal(c.soundBytes > 5000, sound);
        assert.deepEqual([0, 99, 100, 1050, 9999].map(c.indexAt), [0, 0, 1, 10, 19]);
        const all = Buffer.concat(pics); first = first || all; assert(all.equals(first));
      }
    }
  },
  smaller_one_has_its_end_marked() {
    const data = file('low.mkv'), read = d => { const c = new C.Clip({}); c.push(d); return c; };
    assert(read(data).ended()); assert(!read(data.subarray(0, data.length - 13)).ended()); assert(!read(file('clip.mkv')).ended());
    const c = read(data); c.finish(); assert.equal(c.n, 20); assert(Math.abs(c.dur - 2000) < 120, c.dur);
  },
  damaged_file_plays_up_to_the_damage() {
    const data = file('clip.mkv').slice(); data.fill(0, data.length >> 1);
    const c = new C.Clip({}); c.push(data); c.finish(); assert(c.n > 5 && c.n < 20, c.n); assert(c.dur < 100 * c.n + 150, c.dur);
    const cut = new C.Clip({}); cut.push(file('clip_sound.mkv').subarray(0, 60000)); cut.finish(); assert(cut.n > 2 && cut.dur < 100 * cut.n + 200, [cut.n, cut.dur]);
    const none = new C.Clip({}); none.push(new Uint8Array(500)); none.finish(); assert.equal(none.n, 0);
  },
  async one_download_at_a_time() {
    const log = [], open = {};
    const load = (clip, signal, watched) => new Promise((ok, no) => {
      const n = clip.item.path; log.push('+' + n); open[n] = { ok: () => { clip.push(new Uint8Array(10)); ok(); }, no, watched };
      signal.addEventListener('abort', () => { log.push('-' + n); no(new Error('abort')); });
    });
    const q = new C.Queue(load, 35), it = p => ({ path: p, size: 1 }), [a, b, c, d, e] = 'abcde'.split('').map(it);
    const said = async () => { await sleep(1); return log.splice(0).join(' '); };
    const A = q.open(a); q.then([b, c]); assert.equal(await said(), '+a'); assert(open.a.watched());
    open.a.ok(); assert.equal(await said(), '+b'); assert(A.done && !open.b.watched());
    const B = q.open(b); q.then([c, d]); assert.equal(await said(), ''); assert(open.b.watched());        // goes on
    q.open(d); q.then([e]); assert.equal(await said(), '-b +d'); assert(B.error);
    open.d.no(new Error('x')); assert.equal(await said(), '');                                            // it failed: nothing more
    q.open(d); q.then([e]); open.d.ok(); assert.equal(await said(), '+d +e');
    open.e.no(new Error('x')); await said(); q.then([e, c]); assert.equal(await said(), '+c');            // not e again and again
    open.c.ok(); await said(); assert.equal(q.open(a), A); q.then([]); assert.equal(await said(), '');
    q.then([b]); await said(); open.b.ok(); await said(); q.open(d); assert.equal(await said(), '+d');    // over the limit: d was the longest unused
    q.close(); assert.equal(await said(), '-d'); q.close(true); assert.notEqual(q.open(a), A);
  },
  same_motion_as_the_detector() {
    const m = JSON.parse(fs.readFileSync(path.join(dir, 'motion.json')));
    for (const t of m.cases) {
      const mask = C.mask(m.zones[t.zones], m.h);
      assert.equal(mask.reduce((a, b) => a + b), t.watched);
      const c = C.changed(Uint8Array.from(m.frames[t.cur]), Uint8Array.from(m.frames[t.ref]), mask, t.sensitivity);
      assert.equal(c ? c.length : -1, t.changed, JSON.stringify(t));
    }
    // the date and time that the server puts into the picture isn't motion
    const g = C.luma(Uint8Array.from(Buffer.from(m.stamped, 'base64')), 640, 480, 60), s = C.stamp(g, 60, 640, 480);
    assert.deepEqual(s, [2, 31, 54, 57]); assert.equal(C.stamp(Uint8Array.from(m.frames[0]), 60, 640, 480), null);
    assert.equal(C.mask([], 60, s).reduce((a, b) => a + b), 80 * 60 - 120);
  },
  frames_around_motion() {
    const cell = (x, y) => y * 80 + x, block = [];
    for (let x = 24; x < 44; x++) for (let y = 8; y < 20; y++) block.push(cell(x, y));
    assert.deepEqual(C.boxes([...block, cell(79, 59)], 60), [[24, 8, 44, 20]]);
    const ring = []; for (let x = 10; x <= 60; x++) for (let y = 10; y <= 50; y++) if (x === 10 || x === 60 || y === 10 || y === 50) ring.push(cell(x, y));
    assert.deepEqual(C.boxes(ring, 60), []);
  },
  async search_finds_the_same_in_any_order() {
    const pic = k => Uint8Array.from({ length: 4800 }, (_, i) => { const x = i % 80, y = i / 80 | 0, b = 10 + 2 * Math.min(16, Math.max(0, k - 20)); return x >= b && x < b + 20 && y > 7 && y < 20 ? 150 : 90; });
    const run = async (watch, come) => {
      const clip = { n: come ? 9 : 60, done: !come, dur: 15000, time: i => i * 250, pic: i => i, loaded: () => clip.n * 250 }, m = new C.Moves(clip);
      let n = 0;
      if (come) setTimeout(() => { clip.n = 60; clip.done = true; }, 80);
      await C.findMotion(clip, { zones: [], sensitivity: 75 }, () => watch.length ? watch.shift() : 0, async i => i === 5 ? null : { g: pic(i), gh: 60, stamp: null }, (f, c) => { m.add(f, c); n = c; }, () => true);
      assert.equal(n, 60); return m;
    };
    const m = await run([]); assert.equal(m.frames[0], 21); assert(m.frames.length > 10);
    assert.deepEqual((await run([40, 41, 42, 25, 26, 59, 59, 3])).frames, m.frames); assert.deepEqual((await run([], true)).frames, m.frames);
    assert.equal(m.at(20), null); assert(m.at(21)); const last = m.frames[m.frames.length - 1]; assert(m.at(last + 2)); assert.equal(m.at(last + 3), null);
  },
};
(async () => { let bad = 0; for (const [n, f] of Object.entries(tests)) try { await f(); } catch (e) { bad++; console.log(`${n}: ${e.stack}`); } console.log(`${Object.keys(tests).length} tests, ${bad} failed`); process.exit(bad ? 1 : 0); })();
