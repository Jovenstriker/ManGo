"""Round robin among bots, for comparing them fairly: every bot against every other on the same
random pairs of PvPoke's listed Mega Great League teams, each pair played from both sides (so
neither bot gets the better team or seat). Raw results go to a JSON file; every game can be
replayed from its seeds.

    cd POMDP
    python3 -m experiments.round_robin <pairs> <rollouts> [out.json] [bot,bot,...]

The output goes to data/local/results/ unless given as a path. Environment:
  SEED_BASE  the team pairs: pair k is drawn from random.Random(SEED_BASE + k) (default 9000, the
             set the bots were developed on; the confirmation runs used 30000, the compute-matched
             and second-tree runs 50000)
  MATCHUPS   only these matchups instead of every pair of bots: "a/b,a/b,..."
  FOCUS      only matchups with a bot whose name starts so; VS: ... and only against these bots
  WORKERS    processes (default: one per core)
  RESUME     an earlier results file: keep its finished pairs among these bots and skip them

Bot names are those of mango_pomdp.match, plus:
  name#N                     that bot with N rollouts instead of the run's (for matching compute)
  planner-list-old           planner-list before farming down and holding knockouts in its rollouts
  planner-list-mirror-eN     the mirror bot, its model of you choosing at random N% of the time
  planner-list-mirror-20-noend  planner-list-mirror-20 without the exact 1v1 endgame: the rollout
                             partner of pomcp-list-one-blind, differing from it only in the tree
  quantal-list-l<λ>[-a<z>][-e<%>][-s<%>][-g]  the quantal-response bot (see make)
  pomcp-list-mirror-20       POMCP with one tree, over its own decisions, and the 20% mirror model
                             of you; it shields knowing which move is coming, like the planners
  pomcp-list-one-blind       pomcp-list-both without its second tree (over your decisions): the same
                             bot otherwise, its shields blind too. The control for the second tree.

Each game records both bots' thinking time and number of decisions (act, shield, replace)."""
from __future__ import annotations

import json
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from itertools import combinations
from pathlib import Path

from mango_pomdp.pomcp import POMCP, POMCPBoth

RESULTS =Path(__file__).resolve().parents[1] / "data" / "local" / "results"
_cache: dict = {}


def results_path(name: str) -> Path:
    p = Path(name)
    return p if p.parent != Path(".") else RESULTS / p


def make(name, gd, prior, seed, rollouts, teams):
    """A bot by name, with the opponent's team list `teams` (PvPoke's top teams, less its own)."""
    from mango_pomdp.match import make_player
    from mango_pomdp.planner import Planner
    from mango_pomdp.policies import STYLES
    from mango_pomdp.team_prior import TeamListPrior
    base, _, n = name.partition("#")
    if n:
        rollouts = int(n)
    if base == "planner-list-old":
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior), rollouts=rollouts, styles=STYLES, seed=seed,
                       name=name, farm_rollouts=False, hold=False)
    if base.startswith("quantal-list-l"):
        # "-l3" your sharpness; "-a1" keep its default unless the game beats it by that many standard
        # errors; "-e0" how often (%) both sides' play-outs choose at random; "-s0" its own side's
        # play-out randomness (%) apart from yours; "-g" the exact 1v1 endgame.
        from mango_pomdp.equilibrium import Equilibrium
        opts = {p[0]: p[1:] for p in base[len("quantal-list-"):].split("-")}
        return Equilibrium(gd, TeamListPrior(gd, teams, fallback=prior), rollouts=rollouts, seed=seed, name=name,
                           lam=float(opts["l"]), anchor=float(opts["a"]) if "a" in opts else None,
                           play_eps=int(opts["e"]) / 100 if "e" in opts else 0.1,
                           play_eps_self=int(opts["s"]) / 100 if "s" in opts else None, endgame="g" in opts)
    if base == "planner-list-mirror-20-noend":
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior), rollouts=rollouts, styles=("mirror",),
                       endgame=False, seed=seed, name=name, mirror_eps=0.2)
    if base.startswith("planner-list-mirror-e"):
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior), rollouts=rollouts, styles=("mirror",),
                       endgame=True, seed=seed, name=name, mirror_eps=int(base.rsplit("-e", 1)[1]) / 100)
    if base == "pomcp-list-mirror-20":
        from mango_pomdp.pomcp import POMCP
        return POMCP(gd, TeamListPrior(gd, teams, fallback=prior), rollouts=rollouts, styles=("mirror",),
                     mirror_eps=0.2, seed=seed, name=name)
    if base == "pomcp-list-one-blind":
        return OneTreeBlind(gd, TeamListPrior(gd, teams, fallback=prior), rollouts=rollouts, styles=("mirror",),
                            mirror_eps=0.2, seed=seed, name=name)
    return make_player(base, gd, prior, seed, rollouts=rollouts, teams=teams)


class OneTreeBlind(POMCPBoth):
    """pomcp-list-both without the tree over your decisions: they're the 20% mirror's in its
    simulations, as in POMCP. Everything else is the same, blind shields included."""

    def _tree_controllers(self, first, root, seed, style, b):
        return POMCP._tree_controllers(self, first, root, seed, style, b)


class Clocked:
    """Passes a bot through, adding up the time it spends deciding and how many decisions it makes."""

    def __init__(self, inner):
        self.inner, self.secs, self.decisions = inner, 0.0, 0

    def __getattr__(self, name):   # start, observe, before_turn, side, ...
        return getattr(self.inner, name)

    def _timed(self, f, *args):
        t = time.perf_counter()
        try:
            return f(*args)
        finally:
            self.secs += time.perf_counter() - t
            self.decisions += 1

    def act(self, view):
        return self._timed(self.inner.act, view)

    def shield(self, view, move):
        return self._timed(self.inner.shield, view, move)

    def replace(self, view):
        return self._timed(self.inner.replace, view)


def game(job):
    a, b, k, rollouts = job
    from mango_pomdp import gamedata
    from mango_pomdp.match import play
    from mango_pomdp.team_prior import TeamPrior
    if not _cache:
        gd = gamedata.use("mega_great_league")
        _cache.update(gd=gd, prior=TeamPrior(gd))
    gd, prior = _cache["gd"], _cache["prior"]
    rng = random.Random(int(os.environ.get("SEED_BASE", 9000)) + k)
    i, j = rng.sample(gd.team_pool("pvpoke"), 2)
    seeds = [rng.randrange(1 << 30) for _ in range(3)]
    out = []
    t = time.time()
    for swap in (False, True):
        ta, tb = (j, i) if swap else (i, j)
        lists = [[t for x, t in enumerate(gd.teams) if t.source == "pvpoke" and x != h] for h in (ta, tb)]
        pa = Clocked(make(a, gd, prior, seeds[0], rollouts, lists[0]))
        pb = Clocked(make(b, gd, prior, seeds[1], rollouts, lists[1]))
        battle = play(gd, [list(gd.teams[ta].spec), list(gd.teams[tb].spec)], [pa, pb], seed=seeds[2])
        out.append({"a": a, "b": b, "pair": k, "team_a": ta, "team_b": tb, "seeds": seeds,
                    "score_a": {0: 1.0, -1: 0.5, 1: 0.0}[battle.winner], "turns": battle.turn,
                    "think": [pa.secs, pb.secs], "decisions": [pa.decisions, pb.decisions]})
    return out, time.time() - t


def main(argv):
    pairs, rollouts = int(argv[0]), int(argv[1])
    path = results_path(argv[2] if len(argv) > 2 else f"round_robin_{os.environ.get('SEED_BASE', 9000)}.json")
    bots = argv[3].split(",") if len(argv) > 3 else ["pomcp-list-both", "pomcp-list-both-all", "planner-list-mirror-20",
                                                     "planner-list", "pomcp-list-mixed"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.environ.get("MATCHUPS"):
        matchups = [tuple(m.split("/")) for m in os.environ["MATCHUPS"].split(",")]
        bots = list(dict.fromkeys(x for m in matchups for x in m))
    else:
        matchups = list(combinations(bots, 2))
    jobs = [(a, b, k, rollouts) for a, b in matchups for k in range(pairs)]
    if os.environ.get("FOCUS"):
        jobs = [j for j in jobs if j[0].startswith(os.environ["FOCUS"]) or j[1].startswith(os.environ["FOCUS"])]
    if os.environ.get("VS"):
        vs = os.environ["VS"].split(",")
        jobs = [j for j in jobs if j[0] in vs or j[1] in vs]
    games, secs = [], {}
    if os.environ.get("RESUME"):
        old = [g for g in json.load(open(os.environ["RESUME"]))["games"] if g["a"] in bots and g["b"] in bots]
        sides: dict = {}
        for g in old:
            sides.setdefault((g["a"], g["b"], g["pair"]), []).append(g)
        done = {key for key, gs in sides.items() if len(gs) == 2}
        games = [g for key in done for g in sides[key]]
        jobs = [j for j in jobs if (j[0], j[1], j[2]) not in done]
        print(f"resuming: {len(done)} pairs kept, {len(jobs)} to play", flush=True)
    random.Random(1).shuffle(jobs)   # mix cheap and costly matchups across the workers
    meta = {"bots": bots, "pairs": pairs, "rollouts": rollouts, "seed_base": int(os.environ.get("SEED_BASE", 9000))}
    t = time.time()
    with ProcessPoolExecutor(int(os.environ.get("WORKERS", os.cpu_count() or 8))) as pool:
        for n, f in enumerate(as_completed([pool.submit(game, j) for j in jobs]), 1):
            out, s = f.result()
            games += out
            key = tuple(sorted((out[0]["a"], out[0]["b"])))
            secs[key] = secs.get(key, 0.0) + s
            if n % 100 == 0:
                print(f"{n}/{len(jobs)} pairs ({time.time() - t:.0f}s)", flush=True)
                json.dump({**meta, "games": games}, open(path, "w"))
    json.dump({**meta, "games": games, "secs": {f"{a} v {b}": s for (a, b), s in secs.items()}}, open(path, "w"))
    print(f"done: {len(games)} games ({time.time() - t:.0f}s) -> {path}")


if __name__ == "__main__":
    main(sys.argv[1:])
