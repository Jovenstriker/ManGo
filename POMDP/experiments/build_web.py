"""Builds the browser arena as a static site in web/dist, ready for any static host:

  index.html  the arena page (experiments/arena.html) with web/shim.js, which sends its requests to
              the engine in the browser instead of a server, and a few lines reworded for the web;
  shim.js     that;
  engine.js   runs the Python arena (experiments.arena_web) in Pyodide, in a Web Worker;
  bundle.js   the Python files and game data it needs: only PvPoke's top teams, none of your
              recorded ones (the "mine" and "faced" teams in the data file).

    python3 -m experiments.build_web
    python3 -m http.server -d web/dist 8229      # then open http://127.0.0.1:8229
    python3 -m experiments.build_web --publish   # and commit web/dist to the gh-pages branch and push it

--publish puts the site on GitHub Pages (Settings > Pages > Deploy from a branch: gh-pages, root). It makes the
commit from web/dist alone, with a separate index, so the branch checked out here is never touched.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "web" / "dist"
# What `experiments.arena_web` imports, for `pomcp-list-both-all` and the coach (planner-list).
MODULES = [f"mango_pomdp/{m}.py" for m in ("__init__", "battle", "belief", "gamedata", "match", "opponent_model",
                                           "planner", "policies", "pomcp", "team_prior", "timeline")]
MODULES += [f"experiments/{m}.py" for m in ("__init__", "arena", "arena_web", "top_teams")]
DATA = "data/mega_great_league.json"
# The page as served by the arena, then these changes (each must match once).
PAGE_EDITS = [
    ("<title>Battle Arena</title>", '<title>Battle Arena</title>\n<link rel="icon" href="data:,">'),   # no favicon request
    ("<script>\nconst TYPE = {", '<script src="shim.js"></script>\n<script>\nconst TYPE = {'),
    ("Everything runs on this computer.", "The battles run in your browser, and nothing about them is sent anywhere."),
    ('title="Forfeit: counts as a loss, and the battle is saved"', 'title="Forfeit: counts as a loss"'),
    ('"Forfeit this battle? It counts as a loss, and the battle so far is saved."', '"Forfeit this battle? It counts as a loss."'),
    ("Your record against each bot</h3>", "Your record against it, in this browser</h3>"),
    # One opponent, so no picker; 48 rollouts to start with; two paces, turn by turn and real time.
    ('<div class="field"><label for="opponent">', '<div class="field" style="display:none"><label for="opponent">'),
    ('<option value="48">48 rollouts</option>', '<option value="48" selected>48 rollouts</option>'),
    ('\n            <option value="turns:0.8">Turn by turn, slower</option>'
     '\n            <option value="turns:step">Turn by turn, step every turn</option>', ""),
    ('\n            <option value="rt:0.5">Real time, half speed</option>'
     '\n            <option value="rt:0.25">Real time, quarter speed</option>', ""),
    ('"Lost the connection to the arena server. Is it still running?"',
     '"The battle engine stopped answering. Reload the page to start over."'),
    ('"Couldn\'t reach the arena server: "', '"Couldn\'t start the battle engine: "'),
]


def page() -> str:
    html = (ROOT / "experiments" / "arena.html").read_text()
    for old, new in PAGE_EDITS:
        if html.count(old) != 1:
            raise ValueError(f"the arena page changed: {old!r} appears {html.count(old)} times, not once")
        html = html.replace(old, new)
    return html


def data() -> str:
    """The format's data with only PvPoke's teams."""
    raw = json.loads((ROOT / DATA).read_text())
    raw["teams"] = [t for t in raw.get("teams", []) if t.get("source", "pvpoke") == "pvpoke"]
    return json.dumps(raw, separators=(",", ":"))


def bundle() -> str:
    files = {m: (ROOT / m).read_text() for m in MODULES}
    files[DATA] = data()
    return "// Made by experiments.build_web: the Python arena and its data, for engine.js.\n" \
           f"self.ARENA_FILES = {json.dumps(files)};\n"


def git(*args, cwd=ROOT, env=None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def publish(branch: str = "gh-pages"):
    """Commits web/dist as the whole of `branch` (on top of its last commit, if any) and pushes it."""
    head = git("rev-parse", "--short", "HEAD")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git("--work-tree", str(OUT), "add", "-A", "-f", ".", cwd=OUT, env=env)
        tree = git("write-tree", env=env)
    remote = git("ls-remote", "origin", f"refs/heads/{branch}").split()
    parent = []
    if remote:
        git("fetch", "-q", "origin", branch)
        if git("rev-parse", f"{remote[0]}^{{tree}}") == tree:
            print(f"{branch} already has this build")
            return
        parent = ["-p", remote[0]]
    commit = git("commit-tree", tree, *parent, "-m", f"The browser arena, built from {head}")
    git("push", "-q", "origin", f"{commit}:refs/heads/{branch}")
    print(f"pushed {commit[:7]} to {branch}")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    built = {"index.html": page(), "bundle.js": bundle(),
             "engine.js": (ROOT / "web" / "engine.js").read_text(), "shim.js": (ROOT / "web" / "shim.js").read_text(),
             ".nojekyll": ""}   # GitHub Pages serves the files as they are
    for name, text in built.items():
        (OUT / name).write_text(text)
        print(f"{name:11s} {len(text.encode()) / 1024:7.1f} KB")
    print(f"-> {OUT}")
    if "--publish" in sys.argv[1:]:
        publish()


if __name__ == "__main__":
    main()
