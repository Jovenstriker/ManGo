// Lets the arena page (experiments/arena.html) run with no server: its requests to /api/... go to
// the battle engine (engine.js) in this browser instead. The engine runs in a Web Worker, or in the
// page where workers aren't allowed. Your record (the finished games) is kept in this browser's
// storage and handed to the engine at setup, the way the server reads it from games.jsonl.
(() => {
  const GAMES_KEY = "arena.web.games";
  const loadRows = () => {
    try { const v = JSON.parse(localStorage.getItem(GAMES_KEY)); return Array.isArray(v) ? v : []; } catch { return []; }
  };
  const saveRows = (rows) => { try { localStorage.setItem(GAMES_KEY, JSON.stringify(rows)); } catch {} };

  // The loading screen, until the engine is ready (it downloads Python the first time: about 12 MB).
  const cover = document.createElement("div");
  cover.style.cssText = "position:fixed;inset:0;z-index:20;display:flex;flex-direction:column;align-items:center;" +
    "justify-content:center;gap:10px;padding:16px;text-align:center;background:var(--bg,#0f1420);color:var(--text,#e9eef7);" +
    "font:15px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif";
  const title = document.createElement("div"), line = document.createElement("div"), note = document.createElement("div");
  title.style.cssText = "font-weight:800;font-size:22px";
  title.textContent = "Battle Arena";
  line.textContent = "Starting the battle engine…";
  note.style.cssText = "color:var(--muted,#93a0b8);font-size:13px;max-width:420px";
  note.textContent = "The planner runs in your browser. The first visit downloads Python (about 12 MB); later visits are faster.";
  cover.append(title, line, note);
  const show = () => document.body.append(cover);
  if (document.body) show(); else document.addEventListener("DOMContentLoaded", show);
  const status = (text) => { line.textContent = text; };
  const failed = (text) => {
    line.textContent = "The battle engine couldn't start in this browser.";
    note.style.cssText += ";white-space:pre-wrap;text-align:left;font-size:11px;max-height:50vh;overflow:auto;user-select:text";
    note.textContent = text;
  };

  let engineCall = null, resolveReady;
  const ready = new Promise((res) => { resolveReady = res; });
  const done = (call) => { engineCall = call; cover.remove(); resolveReady(); };

  const loadScript = (src) => new Promise((res, rej) => {
    const s = document.createElement("script");
    s.src = src; s.onload = res; s.onerror = () => rej(new Error("couldn't load " + src));
    document.head.append(s);
  });

  let inPage = false;
  async function startInPage(why) {   // no worker: the engine runs in the page (it pauses while the bot thinks)
    if (inPage) return;
    inPage = true;
    try {
      await loadScript("engine.js");
      await loadScript(PYODIDE_URL + "pyodide.js");
      await loadScript("bundle.js");
      const call = await bootEngine(status);
      tickLoop(call);
      done(async (method, arg) => call(method, arg));
    } catch (e) {
      failed((why ? "In a worker: " + why + "\n\nIn the page: " : "") + String((e && e.stack) || e));
    }
  }

  function startWorker() {
    let worker, booted = false, next = 1;
    const waiting = new Map();
    try { worker = new Worker("engine.js"); } catch (e) { return startInPage(String(e)); }
    const giveUp = (why) => { if (!booted) { worker.terminate(); startInPage(why); } };
    worker.onmessage = (e) => {
      const m = e.data;
      if (m.boot === "status") status(m.text);
      else if (m.boot === "error") giveUp(m.text);
      else if (m.boot === "ready") {
        booted = true;
        done((method, arg) => new Promise((res) => {
          const id = next++;
          waiting.set(id, res);
          worker.postMessage({ id, method, arg });
        }));
      } else if (m.id) {
        const res = waiting.get(m.id);
        waiting.delete(m.id);
        if (res) res(m.result);
      }
    };
    worker.onerror = (e) => { e.preventDefault(); giveUp(e.message || "the worker failed to start"); };
  }
  startWorker();

  // The page's requests, answered by the engine as the server would.
  const realFetch = window.fetch.bind(window);
  let savedThisGame = false;
  window.fetch = async (input, opts) => {
    const path = typeof input === "string" ? input : input.url;
    if (!path.startsWith("/api/")) return realFetch(input, opts);
    await ready;
    const method = path.slice(5).split("?")[0];
    const arg = method === "setup" ? loadRows() : opts && opts.body ? JSON.parse(opts.body) : null;
    const result = await engineCall(method, arg);
    if (method === "state" && result && !result.__error) {   // a game just ended: save the record
      if (result.phase === "over" && result.result && !savedThisGame) {
        savedThisGame = true;
        const rows = await engineCall("rows");
        if (Array.isArray(rows)) saveRows(rows);
      } else if (result.phase !== "over") {
        savedThisGame = false;
      }
    }
    const error = result && result.__error;
    return new Response(JSON.stringify(error ? { error } : result),
      { status: error ? 400 : 200, headers: { "Content-Type": "application/json" } });
  };
})();
