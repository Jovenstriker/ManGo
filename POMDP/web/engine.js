// The arena's battle engine: the Python arena (experiments.arena_web) running in Pyodide.
// It runs as a Web Worker, so the page stays responsive while the bot thinks. Where a page can't
// start workers, shim.js loads this file into the page instead and calls bootEngine itself.
// The Python files and game data come from bundle.js (ARENA_FILES), made by experiments.build_web.

const PYODIDE_URL = "https://cdn.jsdelivr.net/npm/pyodide@0.29.5/";
const ROOT = "/home/pyodide/arena/";

const PY_ENTRY = `
import json, sys, traceback
sys.path.insert(0, ${JSON.stringify(ROOT)})
from pathlib import Path
from experiments.arena_web import WebArena

arena = WebArena(Path(${JSON.stringify(ROOT + "local/games.jsonl")}))

def call(method, arg):
    """One request from the page, as JSON in and out. Errors come back as {"__error": message}."""
    try:
        arg = json.loads(arg)
        if method == "setup":
            out = arena.setup(arg)
        elif method == "state":
            out = arena.state()
        elif method == "new":
            arena.new(arg)
            out = {"ok": True}
        elif method == "press":
            arena.press(arg)
            out = {"ok": True}
        elif method == "rows":
            out = arena.rows()
        elif method == "tick":
            arena.tick()
            out = None
        else:
            out = {"__error": "unknown request " + method}
    except (ValueError, KeyError, TypeError) as e:
        out = {"__error": str(e)}
    except Exception:
        out = {"__error": traceback.format_exc()}
    return json.dumps(out)
`;

// Loads Pyodide and the arena; returns call(method, arg) -> result.
async function bootEngine(status) {
  status("Loading Python…");
  const py = await loadPyodide({ indexURL: PYODIDE_URL });
  status("Loading the arena…");
  for (const [path, text] of Object.entries(self.ARENA_FILES)) {
    const full = ROOT + path;
    py.FS.mkdirTree(full.slice(0, full.lastIndexOf("/")));
    py.FS.writeFile(full, text);
  }
  py.runPython(PY_ENTRY);
  const call = py.globals.get("call");
  return (method, arg) => JSON.parse(call(method, JSON.stringify(arg === undefined ? null : arg)));
}

// Moves the battle on every few milliseconds, between the page's requests.
function tickLoop(call) {
  const tick = () => { call("tick"); setTimeout(tick, 10); };
  tick();
}

if (typeof document === "undefined" && typeof importScripts === "function") {
  // In a worker: boot, then answer the page's requests as {id, result}.
  const status = (text) => postMessage({ boot: "status", text });
  const ready = (async () => {
    importScripts(PYODIDE_URL + "pyodide.js", "bundle.js");
    const call = await bootEngine(status);
    tickLoop(call);
    postMessage({ boot: "ready" });
    return call;
  })().catch((e) => { postMessage({ boot: "error", text: String((e && e.stack) || e) }); throw e; });
  self.onmessage = async (e) => {
    const { id, method, arg } = e.data;
    let result;
    try { result = (await ready)(method, arg); } catch (err) { result = { __error: String((err && err.message) || err) }; }
    postMessage({ id, result });
  };
}
