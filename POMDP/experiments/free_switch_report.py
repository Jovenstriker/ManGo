"""The top bots under the free-switch rule (arena rules 4) next to the old rule, on the same team pairs
and seeds, so each comparison is paired: same teams, sides and seeds, only the rule differs.

    cd POMDP
    python3 -m experiments.free_switch_report

Reads data/local/results/: tournament_both_fresh.json and heldout_both.json (old rule, pairs from
30000 and 20000), tournament_pause.json and heldout_pause.json (new rule, the same pairs)."""
from __future__ import annotations

import json

from experiments.round_robin import results_path
from experiments.round_robin_report import cells, held_out_cells, mean_of, report, stat

EARLIER = ("planner-list-mirror-20", "planner-list", "pomcp-list-mixed")


def main() -> None:
    new_d = json.load(open(results_path("tournament_pause.json")))
    report(new_d, json.load(open(results_path("heldout_pause.json"))))
    new, old = cells(new_d), cells(json.load(open(results_path("tournament_both_fresh.json"))))
    print("\nThe two-tree bots against the three before them, old rule → new rule (same pairs), paired change:")
    for a in ("pomcp-list-both", "pomcp-list-both-all"):
        olds, news, chg = [], [], []
        for b in EARLIER:
            o, w = old[(a, b)], new[(a, b)]
            ks = sorted(set(o) & set(w))
            so, sn, sd = stat(o[k] for k in ks), stat(w[k] for k in ks), stat(w[k] - o[k] for k in ks)
            olds.append(so)
            news.append(sn)
            chg.append(sd)
            print(f"  {a:<22} vs {b:<24} {so[0]:.3f} → {sn[0]:.3f}   change {sd[0]:+.3f} ± {sd[1]:.3f}")
        (om, ose), (nm, nse), (cm, cse) = mean_of(olds), mean_of(news), mean_of(chg)
        print(f"  {a:<22} average{'':<20} {om:.3f} ± {ose:.3f} → {nm:.3f} ± {nse:.3f}   change {cm:+.3f} ± {cse:.3f}")
    ho = held_out_cells(json.load(open(results_path("heldout_both.json"))))
    hn = held_out_cells(json.load(open(results_path("heldout_pause.json"))))
    print("\nHeld out, old rule → new rule, same pairs:")
    for key in sorted(hn):
        o, w = ho.get(key, {}), hn[key]
        ks = sorted(set(o) & set(w))
        if ks:
            so, sn, sd = stat(o[k] for k in ks), stat(w[k] for k in ks), stat(w[k] - o[k] for k in ks)
            print(f"  {key[0]:<22} vs {key[1]:<20} {so[0]:.3f} → {sn[0]:.3f}   change {sd[0]:+.3f} ± {sd[1]:.3f}")


if __name__ == "__main__":
    main()
