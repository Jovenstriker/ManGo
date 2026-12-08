'use strict';
/*
 * Minimal browser shims so PvPoke's battle engine and TrainingAI run headless in Node.
 * Nothing in PvPoke's source is modified; its files are evaluated as-is (sloppy-mode
 * scripts in this realm) after these globals are installed.
 *
 *  - $        : a tiny jQuery stand-in with only what the loaded files call:
 *               $.ajax / $.getJSON  -> read a local JSON file (query string dropped); the callback is
 *                                      queued like an async response and run by flushAjax()
 *               $.each              -> jQuery iteration semantics (return false breaks)
 *               $(selector)         -> chainable no-op (GameMaster inserts ranking links into the DOM)
 *  - webRoot, host, siteVersion, settings, window : globals the files read at load time.
 *  - VirtualClock : replaces setTimeout/setInterval/clear* with a virtual-time scheduler, so the
 *               500 ms battle loop, the 6/8/10 s charged-move pause, the 13 s switch window and
 *               the AI's switch delay all happen in order but instantly. Nothing then depends on
 *               wall-clock time.
 *  - makeRng  : seeded PRNG (splitmix32 -> sfc32) installed as Math.random per game.
 */
const fs = require('fs');

const pendingAjax = [];
// Run queued "ajax" callbacks (in the browser they arrive after the calling code has finished).
function flushAjax() { while (pendingAjax.length) pendingAjax.shift()(); }

function installBrowserShims(srcRoot) {
  const g = globalThis;
  g.window = g; // only window.localStorage (custom gamemasters) is referenced, never reached
  g.webRoot = srcRoot.endsWith('/') ? srcRoot : srcRoot + '/';
  g.host = 'https://pvpoke.com/'; // not "localhost": GameMaster loads data/gamemaster.min.json like the live site
  g.siteVersion = 'local';
  g.settings = { gamemaster: 'gamemaster', defaultIVs: 'gamemaster', colorblindMode: false, hardMovesetLinks: false };

  const readJSON = (url) => JSON.parse(fs.readFileSync(String(url).split('?')[0], 'utf8'));

  // Chainable no-op for DOM calls like $("<a>").insertAfter($(".x").eq(2))
  const chain = new Proxy(function () {}, {
    get: (t, k) => (k === Symbol.toPrimitive ? () => '' : k === 'length' ? 0 : chain),
    apply: () => chain,
  });
  const $ = function () { return chain; };
  $.ajax = function (opts) {
    let data;
    try { data = readJSON(opts.url); } catch (e) { if (opts.error) opts.error({}, String(e)); throw e; }
    if (opts.success) pendingAjax.push(() => opts.success(data));
  };
  $.getJSON = function (url, cb) { const d = readJSON(url); if (cb) pendingAjax.push(() => cb(d)); };
  $.each = function (obj, fn) {
    if (Array.isArray(obj)) { for (let i = 0; i < obj.length; i++) if (fn.call(obj[i], i, obj[i]) === false) break; }
    else { for (const k of Object.keys(obj)) if (fn.call(obj[k], k, obj[k]) === false) break; }
    return obj;
  };
  g.$ = g.jQuery = $;
}

/*
 * Virtual-time timers. Ordering: by due time; at equal due time, intervals fire before
 * timeouts, then by creation order. Rationale: in Chrome, setInterval is drift-free (ticks at
 * exactly start + k*500 ms) while every setTimeout PvPoke creates is created a few ms into a
 * tick (after AI computation), so "+X ms" timeouts land just after the tick at the same nominal
 * time. Our own delayed inputs are timeouts as well.
 */
class VirtualClock {
  constructor() { this.reset(); }
  reset() { this.now = 0; this.seq = 0; this.nextId = 1; this.timers = new Map(); this.onCreate = null; }
  add(cb, delay, repeat, args) {
    delay = Math.max(0, Number(delay) || 0);
    const t = { id: this.nextId++, cb, args, delay, repeat, time: this.now + delay, seq: this.seq++, tags: {} };
    this.timers.set(t.id, t);
    if (this.onCreate) this.onCreate(t);
    return t.id;
  }
  clear(id) { this.timers.delete(id); }
  popNext() {
    let best = null;
    for (const t of this.timers.values()) {
      if (!best || t.time < best.time ||
          (t.time === best.time && (t.repeat ? 0 : 1) < (best.repeat ? 0 : 1)) ||
          (t.time === best.time && !!t.repeat === !!best.repeat && t.seq < best.seq)) best = t;
    }
    if (!best) return null;
    this.now = best.time;
    if (best.repeat) best.time += best.delay || 1; else this.timers.delete(best.id);
    return best;
  }
  run(t) { if (typeof t.cb === 'function') t.cb(...(t.args || [])); }
  install(g) {
    g.setTimeout = (cb, d, ...a) => this.add(cb, d, false, a);
    g.setInterval = (cb, d, ...a) => this.add(cb, d, true, a);
    g.clearTimeout = (id) => this.clear(id);
    g.clearInterval = (id) => this.clear(id);
  }
}

function makeRng(seed) {
  let s = (Number(seed) >>> 0) || 0;
  const sm = () => {
    s = (s + 0x9e3779b9) | 0;
    let z = s;
    z = Math.imul(z ^ (z >>> 16), 0x21f0aaad);
    z = Math.imul(z ^ (z >>> 15), 0x735a2d97);
    return (z ^ (z >>> 15)) >>> 0;
  };
  let a = sm(), b = sm(), c = sm(), d = sm();
  const next = () => {
    a |= 0; b |= 0; c |= 0; d |= 0;
    const t = (((a + b) | 0) + d) | 0;
    d = (d + 1) | 0;
    a = b ^ (b >>> 9);
    b = (c + (c << 3)) | 0;
    c = (c << 21) | (c >>> 11);
    c = (c + t) | 0;
    return (t >>> 0) / 4294967296;
  };
  for (let i = 0; i < 12; i++) next();
  return next;
}

module.exports = { installBrowserShims, flushAjax, VirtualClock, makeRng };
