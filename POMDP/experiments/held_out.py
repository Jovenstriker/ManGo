"""Bots against two opponents none of them was built around, on team pairs apart from the round
robin's, each pair played from both sides.

  learned-player      plays as the model learned from your recorded Battle League opponents
                      (mango_pomdp.opponent_model): every shield, throw, switch and pick depends on
                      the situation, sampled the way a person would choose. It reads the battle it's
                      in, so it knows your energy as a counter would.
  style-per-decision  draws one of the four styles fresh for every decision, so no type holds for
                      the battle: it shields like a shielder one time and like a nuker the next.

    cd POMDP
    python3 -m experiments.held_out <pairs> <rollouts> [out.json] [bot,bot,...]

Pair k is drawn from random.Random(PAIR_BASE + k), PAIR_BASE 20000 by default. Bot names are as in
experiments.round_robin. Output goes to data/local/results/ unless given as a path."""
from __future__ import annotations

import json
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

from experiments.round_robin import make, results_path

HELD_OUT = ["learned-player", "style-per-decision"]
_cache: dict = {}


class StylePerDecision:
    """Draws one of the four styles fresh for every decision it makes."""

    def __init__(self, seed: int):
        from mango_pomdp.policies import STYLES, Heuristic
        self.rng = random.Random(seed)
        self.styles = [Heuristic(s, eps=0.1, seed=seed + i) for i, s in enumerate(STYLES)]
        self.name = "style-per-decision"

    def act(self, view):
        return self.rng.choice(self.styles).act(view)

    def shield(self, view, move):
        return self.rng.choice(self.styles).shield(view, move)

    def replace(self, view):
        return self.rng.choice(self.styles).replace(view)


def held_out(name, battle, side, seed):
    if name == "learned-player":
        from mango_pomdp.opponent_model import Learned, default_model
        return Learned(default_model(), battle, side, seed)
    return StylePerDecision(seed)


def game(job):
    bot, opp, k, rollouts = job
    from mango_pomdp import gamedata
    from mango_pomdp.battle import Battle
    from mango_pomdp.team_prior import TeamPrior, build_team
    if not _cache:
        gd = gamedata.use("mega_great_league")
        _cache.update(gd=gd, prior=TeamPrior(gd))
    gd, prior = _cache["gd"], _cache["prior"]
    rng = random.Random(int(os.environ.get("PAIR_BASE", 20000)) + k)
    i, j = rng.sample(gd.team_pool("pvpoke"), 2)
    seeds = [rng.randrange(1 << 30) for _ in range(3)]
    out = []
    for swap in (False, True):
        tb, to = (j, i) if swap else (i, j)
        listed = [t for x, t in enumerate(gd.teams) if t.source == "pvpoke" and x != tb]
        battle = Battle([build_team(gd, gd.teams[tb].spec), build_team(gd, gd.teams[to].spec)], seed=seeds[2])
        players = [make(bot, gd, prior, seeds[0], rollouts, listed), held_out(opp, battle, 1, seeds[1])]
        for side, p in enumerate(players):
            if hasattr(p, "start"):
                p.start(side)
        observers = [p for p in players if hasattr(p, "observe")]
        for o in observers:
            o.observe(battle.log)
        battle.play(players, observers)
        out.append({"bot": bot, "opp": opp, "pair": k, "team_bot": tb, "team_opp": to, "seeds": seeds,
                    "score": {0: 1.0, -1: 0.5, 1: 0.0}[battle.winner], "turns": battle.turn})
    return out


def main(argv):
    pairs, rollouts = int(argv[0]), int(argv[1])
    path = results_path(argv[2] if len(argv) > 2 else "held_out.json")
    bots = argv[3].split(",") if len(argv) > 3 else ["pomcp-list-both", "pomcp-list-both-all"]
    path.parent.mkdir(parents=True, exist_ok=True)
    jobs = [(b, o, k, rollouts) for b in bots for o in HELD_OUT for k in range(pairs)]
    random.Random(2).shuffle(jobs)
    meta = {"bots": bots, "held_out": HELD_OUT, "pairs": pairs, "rollouts": rollouts,
            "pair_base": int(os.environ.get("PAIR_BASE", 20000))}
    t = time.time()
    games = []
    with ProcessPoolExecutor(int(os.environ.get("WORKERS", os.cpu_count() or 8))) as pool:
        for n, f in enumerate(as_completed([pool.submit(game, j) for j in jobs]), 1):
            games += f.result()
            if n % 100 == 0:
                print(f"{n}/{len(jobs)} pairs ({time.time() - t:.0f}s)", flush=True)
                json.dump({**meta, "games": games}, open(path, "w"))
    json.dump({**meta, "games": games}, open(path, "w"))
    print(f"done: {len(games)} games ({time.time() - t:.0f}s) -> {path}")


if __name__ == "__main__":
    main(sys.argv[1:])
