"""Every bot shielding blind (arena bots version 2), and what changed from when the planner family
knew which move was coming, on the same team pairs and seeds.

    cd POMDP
    python3 -m experiments.blind_report

Reads data/local/results/: blind_50000.json and blind_held_out.json (all blind; pairs from 50000 and
20000), compute_tree_50000.json (the same pairs; pomcp-list-both and pomcp-list-one-blind already
blind, the baselines not) and heldout_pause.json (the held-out step before, pairs from 20000)."""
from __future__ import annotations

import json

from experiments.round_robin import results_path
from experiments.round_robin_report import cells, held_out_cells, report, stat

BASELINES = ("planner-list-mirror-20", "planner-list", "pomcp-list-mixed")


def per_pair(c, keys) -> tuple[float, float]:
    common = set.intersection(*[set(c[k]) for k in keys])
    return stat(sum(c[k][p] for k in keys) / len(keys) for p in sorted(common))


def main() -> None:
    blind_d = json.load(open(results_path("blind_50000.json")))
    report(blind_d, json.load(open(results_path("blind_held_out.json"))))
    new, old = cells(blind_d), cells(json.load(open(results_path("compute_tree_50000.json"))))

    print("\nThe blind bots against the three baselines, which now shield blind too (same pairs, 12 rollouts):")
    for bot in ("pomcp-list-both", "pomcp-list-one-blind"):
        for b in BASELINES:
            o, w = old[(bot, b)], new[(bot, b)]
            ks = sorted(set(o) & set(w))
            d = stat(w[k] - o[k] for k in ks)
            print(f"  {bot:<22} vs {b:<24} {stat(o[k] for k in ks)[0]:.3f} → {stat(w[k] for k in ks)[0]:.3f}"
                  f"   change {d[0]:+.3f} ± {d[1]:.3f}")
        before = per_pair(old, [(bot, b) for b in BASELINES])
        after = per_pair(new, [(bot, b) for b in BASELINES])
        common = set.intersection(*[set(old[(bot, b)]) & set(new[(bot, b)]) for b in BASELINES])
        chg = stat(sum(new[(bot, b)][k] - old[(bot, b)][k] for b in BASELINES) / 3 for k in sorted(common))
        print(f"  {bot:<22} average{'':<20} {before[0]:.3f} ± {before[1]:.3f} → {after[0]:.3f} ± {after[1]:.3f}"
              f"   change {chg[0]:+.3f} ± {chg[1]:.3f}")
    o, w = old[("pomcp-list-both", "pomcp-list-one-blind")], new[("pomcp-list-both", "pomcp-list-one-blind")]
    # Their own shields were blind in both runs, but not the shields in their simulations (the styles').
    print(f"  pomcp-list-both vs pomcp-list-one-blind (own shields blind both times): {stat(o.values())[0]:.3f} → "
          f"{stat(w.values())[0]:.3f} ± {stat(w.values())[1]:.3f}")

    print("\nThe second tree, everyone blind: with it minus without, against the same opponents, same pairs:")
    opps = [b for b in blind_d["bots"] if b not in ("pomcp-list-both", "pomcp-list-one-blind")]
    for b in opps:
        x, y = new[("pomcp-list-both", b)], new[("pomcp-list-one-blind", b)]
        ks = sorted(set(x) & set(y))
        d = stat(x[k] - y[k] for k in ks)
        print(f"  vs {b:<24} {stat(x[k] for k in ks)[0]:.3f} vs {stat(y[k] for k in ks)[0]:.3f}   difference {d[0]:+.3f} ± {d[1]:.3f}")
    common = set.intersection(*[set(new[("pomcp-list-both", b)]) & set(new[("pomcp-list-one-blind", b)]) for b in opps])
    d = stat(sum(new[("pomcp-list-both", b)][k] - new[("pomcp-list-one-blind", b)][k] for b in opps) / len(opps)
             for k in sorted(common))
    print(f"  average difference {d[0]:+.3f} ± {d[1]:.3f}")

    ho = held_out_cells(json.load(open(results_path("heldout_pause.json"))))
    hn = held_out_cells(json.load(open(results_path("blind_held_out.json"))))
    print("\nHeld out, before → now (same pairs; style-per-decision shields blind now, learned-player as fitted):")
    for key in sorted(hn):
        if key in ho:
            ks = sorted(set(ho[key]) & set(hn[key]))
            d = stat(hn[key][k] - ho[key][k] for k in ks)
            print(f"  {key[0]:<22} vs {key[1]:<20} {stat(ho[key][k] for k in ks)[0]:.3f} → "
                  f"{stat(hn[key][k] for k in ks)[0]:.3f}   change {d[0]:+.3f} ± {d[1]:.3f}")


if __name__ == "__main__":
    main()
