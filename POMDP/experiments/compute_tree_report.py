"""Does the two-tree bot win because it thinks longer, and is it the second tree that wins?

    cd POMDP
    python3 -m experiments.compute_tree_report [compute_tree_50000.json]

Reads the run of scratch run_compute_tree.sh (experiments.round_robin with MATCHUPS, team pairs from
50000, which no bot was developed or checked on):
- thinking time per game for every bot, as measured;
- pomcp-list-both and -all (12 rollouts) against the three baselines given about twice their
  thinking time, and pomcp-list-both against the same baselines at 12, on the same pairs;
- the second tree: pomcp-list-both against pomcp-list-one-blind (the same bot without it), both of
  them against pomcp-list-mirror-20 (one tree, shields knowing the move), and the paired difference
  between with and without it against the three baselines."""
from __future__ import annotations

import json
import sys
from collections import defaultdict

from experiments.round_robin import results_path
from experiments.round_robin_report import cells, stat

BOTH, ALL, ONE, INFORMED = "pomcp-list-both", "pomcp-list-both-all", "pomcp-list-one-blind", "pomcp-list-mirror-20"
BASELINES = {"planner-list-mirror-20": "planner-list-mirror-20#26", "planner-list": "planner-list#31",
             "pomcp-list-mixed": "pomcp-list-mixed#25"}


def fmt(s) -> str:
    return f"{s[0]:.3f} ± {s[1]:.3f}"


def paired(c, a, b, a2, b2) -> tuple[float, float]:
    """Per team pair, a's score against b minus a2's against b2."""
    x, y = c[(a, b)], c[(a2, b2)]
    return stat(x[k] - y[k] for k in sorted(set(x) & set(y)))


def per_pair(c, plus, minus=()) -> tuple[float, float]:
    """The average over several matchups played on the same team pairs, taken per pair (so the
    standard error allows for their sharing the pairs): the mean of the `plus` cells, less the mean
    of the `minus` cells."""
    keys = set.intersection(*[set(c[m]) for m in [*plus, *minus]])
    def at(k):
        v = sum(c[m][k] for m in plus) / len(plus)
        return v - (sum(c[m][k] for m in minus) / len(minus) if minus else 0.0)
    return stat(at(k) for k in sorted(keys))


def main(path: str) -> None:
    d = json.load(open(results_path(path)))
    c = cells(d)
    print(f"{len(d['games'])} games on team pairs from {d.get('seed_base')}, {min(len(v) for v in c.values())}+ "
          f"pairs per matchup, both sides\n")

    t = defaultdict(lambda: [0.0, 0])
    for g in d["games"]:
        for bot, s in zip((g["a"], g["b"]), g["think"]):
            t[bot][0] += s
            t[bot][1] += 1
    ref = t[BOTH][0] / t[BOTH][1]
    print("Thinking time per game (seconds, and relative to pomcp-list-both):")
    for bot, (s, n) in sorted(t.items(), key=lambda kv: -kv[1][0] / kv[1][1]):
        print(f"  {bot:<28}{s / n:>6.2f}  {s / n / ref:>5.2f}×")

    print("\n1. Against the baselines given about twice the thinking time (row bot at 12 rollouts):")
    for bot in (BOTH, ALL):
        rows = [stat(c[(bot, big)].values()) for big in BASELINES.values()]
        cols = "   ".join(f"{big} {fmt(s)}" for big, s in zip(BASELINES.values(), rows))
        print(f"  {bot:<22} {cols}   average {fmt(per_pair(c, [(bot, big) for big in BASELINES.values()]))}")
    print(f"  {BOTH} against the same baselines at 12 rollouts, same pairs, and what the extra time bought them:")
    eq, gain = [], []
    for base, big in BASELINES.items():
        s, g = stat(c[(BOTH, base)].values()), paired(c, BOTH, base, BOTH, big)
        eq.append(s)
        gain.append(g)
        # Its score against BOTH is 1 − BOTH's, so its change is BOTH's score against it at 12 less at twice.
        print(f"    vs {base:<24} {fmt(s)}   with twice the time, its score against {BOTH} "
              f"changes by {g[0]:+.3f} ± {g[1]:.3f}")
    g = per_pair(c, [(BOTH, base) for base in BASELINES], [(BOTH, big) for big in BASELINES.values()])
    print(f"    average {fmt(per_pair(c, [(BOTH, base) for base in BASELINES]))}; "
          f"the baselines' average gain from twice the time {g[0]:+.3f} ± {g[1]:.3f}")

    print("\n2. The second tree (all at 12 rollouts):")
    print(f"  {BOTH} vs {ONE} (the same bot without it): {fmt(stat(c[(BOTH, ONE)].values()))}")
    print(f"  {BOTH} vs {INFORMED} (one tree, shields knowing the move): {fmt(stat(c[(BOTH, INFORMED)].values()))}")
    print(f"  {ONE} vs {INFORMED} (blind vs informed shields, one tree each): {fmt(stat(c[(ONE, INFORMED)].values()))}")
    print("  Against the three baselines, with the second tree and without it (same pairs), and the paired difference:")
    diffs = []
    for base in BASELINES:
        w, wo, df = stat(c[(BOTH, base)].values()), stat(c[(ONE, base)].values()), paired(c, BOTH, base, ONE, base)
        diffs.append(df)
        print(f"    vs {base:<24} with {fmt(w)}   without {fmt(wo)}   difference {df[0]:+.3f} ± {df[1]:.3f}")
    m, se = per_pair(c, [(BOTH, base) for base in BASELINES], [(ONE, base) for base in BASELINES])
    print(f"    average difference {m:+.3f} ± {se:.3f}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "compute_tree_50000.json")
