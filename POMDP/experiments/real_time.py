"""Bot against bot with the arena's real-time pacing, to see what real time costs a bot.

`play_paced` runs a battle the way the arena's real time does (arena.Game._run): a countdown, then
each turn a wait (half a second; more after a charged move or a faint; none after a pause nobody
switched in), and then both players are asked. A bot that thinks ahead (realtime.RealTime) gets
`ponder` calls for the whole wait; a wait it has nothing left to think about is skipped, as there's
no one watching. Every answer is timed, since time spent once asked is what holds a turn up.

    python3 -m experiments.real_time --bot pomcp-rt --foe pomcp-list-both-all:z_switch=2 --rollouts 96 --pairs 25

Each pair of PvPoke top teams is played twice, sides swapped. Rows go to data/local/real_time/.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from pathlib import Path

from experiments.arena import CHARGE_PAUSE, COUNTDOWN, FAINT_PAUSE, FORMAT, LISTED_SHARE, TURN_SECONDS
from mango_pomdp.battle import Battle, View
from mango_pomdp.gamedata import use
from mango_pomdp.match import make_player
from mango_pomdp.team_prior import TeamPrior, build_team

OUT = Path(__file__).resolve().parent.parent / "data" / "local" / "real_time"


class Clocked:
    """A player whose answers are timed: (kind, seconds) for each act, shield and replace."""

    def __init__(self, inner):
        self.inner, self.took = inner, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _timed(self, kind, f, *args):
        t = time.perf_counter()
        out = f(*args)
        self.took.append((kind, time.perf_counter() - t))
        return out

    def act(self, view):
        return self._timed("act", self.inner.act, view)

    def shield(self, view, move):
        return self._timed("shield", self.inner.shield, view, move)

    def replace(self, view):
        return self._timed("replace", self.inner.replace, view)


def play_paced(gd, teams, players, seed: int, speed: float = 1.0) -> Battle:
    """One battle with the arena's real-time waits, `players` wrapped in Clocked."""
    b = Battle([build_team(gd, teams[0]), build_team(gd, teams[1])], seed=seed)
    for side, p in enumerate(players):
        if hasattr(p, "start"):
            p.start(side)
    observers = [p for p in players if hasattr(p, "observe")]
    for o in observers:
        o.observe(b.log)
    thinkers = [(s, p) for s, p in enumerate(players) if hasattr(p.inner, "ponder")]
    wait = COUNTDOWN
    while not b.done:
        pausing = bool(b.pause)
        for o in observers:
            if hasattr(o, "before_turn") and not pausing:
                o.before_turn(View(b, o.side))
        for s, p in thinkers:   # the arena has one bot; here each thinker gets the whole wait
            if wait > 0:
                p.inner.ponder(View(b, s), wait)
        start = len(b.log)
        b.step(players)
        new = b.log[start:]
        for o in observers:
            o.observe(new)
        wait = TURN_SECONDS / speed if new or not pausing else 0.0
        if any(e.kind == "charged" for e in new):
            wait += CHARGE_PAUSE
        if any(e.kind == "faint" for e in new):
            wait += FAINT_PAUSE
    return b


def summary(took: list) -> dict:
    """Answer times by kind: count, median, 90th percentile, max (seconds)."""
    out = {}
    for kind in ("act", "shield", "replace"):
        xs = sorted(t for k, t in took if k == kind)
        if xs:
            out[kind] = {"n": len(xs), "median": round(statistics.median(xs), 4),
                         "p90": round(xs[min(len(xs) - 1, int(0.9 * len(xs)))], 4), "max": round(xs[-1], 4)}
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bot", default="pomcp-rt")
    ap.add_argument("--foe", default="pomcp-list-both-all:z_switch=2")
    ap.add_argument("--rollouts", type=int, default=96)
    ap.add_argument("--pairs", type=int, default=25)
    ap.add_argument("--first-pair", type=int, default=0, help="skip the pairs before this one (still drawn)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    gd = use(FORMAT)
    prior = TeamPrior(gd, top_n=len(gd.ranked))
    listed = [t for t in gd.teams if t.source == "pvpoke"]
    out = args.out or OUT / f"{args.bot.replace(':', '_')}_vs_{args.foe.replace(':', '_')}_r{args.rollouts}_seed{args.seed}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    for k in range(args.pairs):
        a, c = rng.sample(range(len(listed)), 2)
        seed = rng.randrange(1 << 30)
        if k < args.first_pair:
            continue
        for swap in (False, True):
            ours, theirs = (c, a) if swap else (a, c)
            teams = [listed[ours].spec, listed[theirs].spec]
            bot = make_player(args.bot, gd, prior, seed, rollouts=args.rollouts,
                              teams=[t for t in listed if t.spec != teams[0]], listed_share=LISTED_SHARE)
            foe = make_player(args.foe, gd, prior, seed + 1, rollouts=args.rollouts,
                              teams=[t for t in listed if t.spec != teams[1]], listed_share=LISTED_SHARE)
            players = [Clocked(bot), Clocked(foe)]
            t0 = time.perf_counter()
            b = play_paced(gd, teams, players, seed)
            row = {"pair": k, "swap": swap, "ours": ours, "theirs": theirs, "seed": seed, "bot": args.bot, "foe": args.foe, "rollouts": args.rollouts,
                   "result": b.reward(0), "turns": b.turn, "secs": round(time.perf_counter() - t0, 1),
                   "bot_took": summary(players[0].took), "foe_took": summary(players[1].took)}
            if hasattr(bot, "asked"):
                acts = [x for x in bot.asked if x[0] == "act" and x[1] is not None]
                row["bot_acts"] = {"searched": len(acts), "foreseen": sum(x[1] > 0 for x in acts),
                                   "full": sum(x[2] >= args.rollouts for x in acts),
                                   "rounds_mean": round(statistics.mean(x[2] for x in acts), 1) if acts else None}
            with out.open("a") as f:
                f.write(json.dumps(row) + "\n")
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
