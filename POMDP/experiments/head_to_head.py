"""Head to head: one player against another on random pairs of listed Mega Great League teams.

    python3 -m experiments.head_to_head pomcp-list-mixed planner-list-mixed --pairs 150 --rollouts 12
    python3 -m experiments.head_to_head my_bot.py "pomcp-list-both-all:z_switch=2" --pairs 20 --rollouts 48

A player is a name from mango_pomdp/match.py or the path to your own bot's file (example_bot.py).

Each pair of teams is played twice with the sides swapped, so team strength cancels, and each
player's list prior leaves out its own team. With --unlisted it leaves out both teams, so
neither side's real team is on the list the other's belief knows, as with most real opponents.
The score is the first player's win rate (a draw counts half), with a standard error over pairs.
--format picks the data (mega_great_league, or an older copy such as mega_great_league_2026_11), and
--out writes each pair's score, so two runs on the same pairs can be compared pair by pair.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import time
from concurrent.futures import ProcessPoolExecutor

from mango_pomdp import gamedata
from mango_pomdp.match import make_player, play, valid_player
from mango_pomdp.team_prior import TeamPrior

SCORE = {0: 1.0, -1: 0.5, 1: 0.0}


def game(job):
    a, b, k, rollouts, unlisted, fmt = job
    gd = gamedata.use(fmt)
    prior = TeamPrior(gd)
    rng = random.Random(1000 + k)
    i, j = rng.sample(range(len(gd.teams)), 2)
    seeds = [rng.randrange(1 << 30) for _ in range(3)]
    out = 0.0
    for swap in (False, True):
        ti, tj = (j, i) if swap else (i, j)   # player a plays team ti
        hide_a, hide_b = ({ti, tj}, {ti, tj}) if unlisted else ({ti}, {tj})
        pa = make_player(a, gd, prior, seeds[0], rollouts=rollouts,
                         teams=[t for x, t in enumerate(gd.teams) if x not in hide_a])
        pb = make_player(b, gd, prior, seeds[1], rollouts=rollouts,
                         teams=[t for x, t in enumerate(gd.teams) if x not in hide_b])
        battle = play(gd, [list(gd.teams[ti].spec), list(gd.teams[tj].spec)], [pa, pb], seed=seeds[2])
        out += SCORE[battle.winner]
    return out / 2


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--pairs", type=int, default=150)
    ap.add_argument("--rollouts", type=int, default=12)
    ap.add_argument("--unlisted", action="store_true", help="leave both teams off both players' lists")
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--format", default="mega_great_league", help="the data file in data/, without .json")
    ap.add_argument("--first-pair", type=int, default=0)
    ap.add_argument("--out", default=None, help="a JSON lines file for each pair's score")
    args = ap.parse_args()
    for name in (args.a, args.b):
        if not valid_player(name):
            raise SystemExit(f"no file {name!r}" if name.endswith(".py") else f"unknown player {name!r}")
    start = time.time()
    with ProcessPoolExecutor(args.workers) as pool:
        ks = range(args.first_pair, args.first_pair + args.pairs)
        xs = list(pool.map(game, [(args.a, args.b, k, args.rollouts, args.unlisted, args.format) for k in ks],
                           chunksize=2))
    if args.out:
        with open(args.out, "a") as f:
            for k, x in zip(ks, xs):
                f.write(json.dumps({"pair": k, "a": args.a, "b": args.b, "rollouts": args.rollouts,
                                    "format": args.format, "unlisted": args.unlisted, "score": x}) + "\n")
    m = sum(xs) / len(xs)
    se = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1) / len(xs)) if len(xs) > 1 else float("nan")
    print(f"{args.a} vs {args.b}, {args.rollouts} rollouts, {args.format}{', teams unlisted' if args.unlisted else ''}: "
          f"{m:.3f} ± {se:.3f} over {len(xs)} team pairs × 2 sides ({time.time() - start:.0f}s)")


if __name__ == "__main__":
    main()
