"""The top bots under the final rules (arena rules 5, bots 2): every bot shielding blind, a free switch
in the pause after every charged move except after a faint. Same team pairs and seeds as the runs
before, so each change is paired.

    cd POMDP
    python3 -m experiments.final_report

Reads data/local/results/: final_50000.json and final_held_out.json (pairs from 50000 and 20000), and
for the changes blind_50000.json and blind_held_out.json (the same, with a free switch after a faint
for the side that didn't faint)."""
from __future__ import annotations

import json

from experiments.round_robin import results_path
from experiments.round_robin_report import cells, held_out_cells, report, stat

BOTH, ONE = "pomcp-list-both", "pomcp-list-one-blind"


def field_average(c, bot, opps) -> dict:
    """Per team pair, the bot's score averaged over these opponents."""
    common = set.intersection(*[set(c[(bot, o)]) for o in opps])
    return {k: sum(c[(bot, o)][k] for o in opps) / len(opps) for k in common}


def main() -> None:
    d = json.load(open(results_path("final_50000.json")))
    report(d, json.load(open(results_path("final_held_out.json"))))
    new, old = cells(d), cells(json.load(open(results_path("blind_50000.json"))))
    bots = d["bots"]

    print("\nEach bot's average over the other five, per team pair (so the error allows for shared pairs),")
    print("and the change from the run with a free switch after a faint (same pairs):")
    for bot in bots:
        opps = [o for o in bots if o != bot]
        n, o = field_average(new, bot, opps), field_average(old, bot, opps)
        ks = sorted(set(n) & set(o))
        sn, dc = stat(n.values()), stat(n[k] - o[k] for k in ks)
        print(f"  {bot:<24} {sn[0]:.3f} ± {sn[1]:.3f}   (was {stat(o[k] for k in ks)[0]:.3f}; change {dc[0]:+.3f} ± {dc[1]:.3f})")

    print("\nThe second tree: pomcp-list-both against the same bot without it, and against the other four:")
    print(f"  head to head {stat(new[(BOTH, ONE)].values())[0]:.3f} ± {stat(new[(BOTH, ONE)].values())[1]:.3f}")
    opps = [b for b in bots if b not in (BOTH, ONE)]
    for b in opps:
        x, y = new[(BOTH, b)], new[(ONE, b)]
        ks = sorted(set(x) & set(y))
        df = stat(x[k] - y[k] for k in ks)
        print(f"  vs {b:<24} {stat(x[k] for k in ks)[0]:.3f} vs {stat(y[k] for k in ks)[0]:.3f}   difference {df[0]:+.3f} ± {df[1]:.3f}")
    w, wo = field_average(new, BOTH, opps), field_average(new, ONE, opps)
    ks = sorted(set(w) & set(wo))
    df = stat(w[k] - wo[k] for k in ks)
    print(f"  average difference against the four {df[0]:+.3f} ± {df[1]:.3f}")

    ho = held_out_cells(json.load(open(results_path("blind_held_out.json"))))
    hn = held_out_cells(json.load(open(results_path("final_held_out.json"))))
    print("\nHeld out, the change from the run with a free switch after a faint (same pairs):")
    for key in sorted(hn):
        if key in ho:
            ks = sorted(set(ho[key]) & set(hn[key]))
            dc = stat(hn[key][k] - ho[key][k] for k in ks)
            print(f"  {key[0]:<22} vs {key[1]:<20} {stat(ho[key][k] for k in ks)[0]:.3f} → "
                  f"{stat(hn[key][k] for k in ks)[0]:.3f}   change {dc[0]:+.3f} ± {dc[1]:.3f}")


if __name__ == "__main__":
    main()
