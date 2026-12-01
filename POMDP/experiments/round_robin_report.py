"""A round robin's results (experiments.round_robin): each bot's score against each other bot (a win
1, a tie ½, averaged over both sides of every team pair), its average over the field with the
standard error, its weakest matchup, and, where recorded, its thinking time per decision.

    cd POMDP
    python3 -m experiments.round_robin_report <results.json> [<held_out.json>]

With a held-out file (experiments.held_out), each bot's scores against the held-out opponents too."""
from __future__ import annotations

import json
import math
import sys

from experiments.round_robin import results_path


def stat(xs) -> tuple[float, float]:
    xs = list(xs)
    m = sum(xs) / len(xs)
    se = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1) / len(xs)) if len(xs) > 1 else float("nan")
    return m, se


def mean_of(stats) -> tuple[float, float]:
    """Average of independent cells, with the standard error of that average."""
    return sum(m for m, _ in stats) / len(stats), math.sqrt(sum(se ** 2 for _, se in stats)) / len(stats)


def cells(d: dict) -> dict:
    """(a, b) -> {pair: a's score averaged over both sides}, both ways round."""
    by: dict = {}
    for g in d["games"]:
        by.setdefault((g["a"], g["b"], g["pair"]), []).append(g["score_a"])
    out: dict = {}
    for (a, b, k), xs in by.items():
        if len(xs) == 2:
            out.setdefault((a, b), {})[k] = sum(xs) / 2
            out.setdefault((b, a), {})[k] = 1 - sum(xs) / 2
    return out


def think(d: dict) -> dict:
    """bot -> (seconds per decision, decisions per game), over its games."""
    secs: dict = {}
    for g in d["games"]:
        if "think" not in g:
            continue
        for bot, s, n in zip((g["a"], g["b"]), g["think"], g["decisions"]):
            t = secs.setdefault(bot, [0.0, 0, 0])
            t[0] += s
            t[1] += n
            t[2] += 1
    return {bot: (s / max(n, 1), n / games) for bot, (s, n, games) in secs.items()}


def held_out_cells(d: dict) -> dict:
    by: dict = {}
    for g in d["games"]:
        by.setdefault((g["bot"], g["opp"], g["pair"]), []).append(g["score"])
    out: dict = {}
    for (bot, opp, k), xs in by.items():
        if len(xs) == 2:
            out.setdefault((bot, opp), {})[k] = sum(xs) / 2
    return out


def report(d: dict, held: dict | None = None) -> None:
    bots = d["bots"]
    c = cells(d)
    present = [b for b in bots if any((b, x) in c for x in bots)]
    n = min(len(v) for v in c.values())
    print(f"{len(d['games'])} games: {n}+ team pairs per matchup, both sides, {d['rollouts']} rollouts "
          f"(name#N: N), team pairs from {d.get('seed_base', '?')}\n")
    width = max(len(b) for b in present) + 2
    se = sum(stat(v.values())[1] for v in c.values()) / len(c)
    print(f"Row bot's score against the column bot (each cell ± about {se:.3f}):")
    print(" " * width + "".join(f"{k + 1:>8}" for k in range(len(present))))
    for i, a in enumerate(present):
        row = "".join(f"{'—':>8}" if a == b else f"{stat(c[(a, b)].values())[0]:>8.3f}" if (a, b) in c else f"{'':>8}"
                      for b in present)
        print(f"{f'{i + 1} {a}':<{width}}{row}")
    t = think(d)
    print(f"\n{'bot':<{width}}{'average over its opponents':>28}   weakest matchup" + ("   s/decision" if t else ""))
    rows = []
    for a in present:
        others = [b for b in present if b != a and (a, b) in c]
        m, se = mean_of([stat(c[(a, b)].values()) for b in others])
        worst = min(others, key=lambda b: stat(c[(a, b)].values())[0])
        rows.append((m, se, a, worst, stat(c[(a, worst)].values())))
    for m, se, a, worst, (wm, wse) in sorted(rows, reverse=True):
        extra = f"   {t[a][0]:.3f}" if a in t else ""
        print(f"{a:<{width}}{m:>21.3f} ± {se:.3f}   {worst} {wm:.3f} ± {wse:.3f}{extra}")
    if held:
        h = held_out_cells(held)
        print("\nAgainst the held-out opponents:")
        for bot in held["bots"]:
            print(f"  {bot:<{width}}" + "   ".join(f"{opp} {stat(h[(bot, opp)].values())[0]:.3f} ± "
                                                    f"{stat(h[(bot, opp)].values())[1]:.3f}"
                                                    for opp in held["held_out"] if (bot, opp) in h))


if __name__ == "__main__":
    report(json.load(open(results_path(sys.argv[1]))),
           json.load(open(results_path(sys.argv[2]))) if len(sys.argv) > 2 else None)
