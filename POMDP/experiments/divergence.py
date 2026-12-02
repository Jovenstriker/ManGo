"""Why pomcp-list-both-all beats pomcp-list-both: replay their games against the same opponents,
recording every decision, and find where each pair of games first differs.

In the round robin both bots sit in the same seat against each opponent, on the same team pairs
with the same seeds. So for a given pair and side, the game of pomcp-list-both against X and the
game of pomcp-list-both-all against X are the same game until the first decision where the two
bots choose differently (the opponent sees the same thing until then, so it chooses the same).
Everything after that decision, and the change in the result, follows from it. Grouping the games
by what that first different decision was splits the difference in score exactly.

    cd POMDP
    python3 -m experiments.divergence            # replay (about half an hour on 10 cores)
    python3 -m experiments.divergence report     # the tables, from the saved replay

Replays the games of data/local/results/final_50000.json (the final rules) and saves them to
data/local/results/divergence_50000.json. Each replayed game is checked against its saved result."""
from __future__ import annotations

import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed

from experiments.round_robin import _cache, make, results_path
from experiments.round_robin_report import stat

A, B = "pomcp-list-both", "pomcp-list-both-all"
OPPONENTS = ("pomcp-list-one-blind", "planner-list-mirror-20", "planner-list", "pomcp-list-mixed")
SOURCE, OUT = "final_50000.json", "divergence_50000.json"


class Recorder:
    """Passes a bot through, recording each decision with the true state at the time."""

    def __init__(self, inner, battle_ref):
        self.inner, self.ref, self.decisions = inner, battle_ref, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _state(self, s):
        b = self.ref[0]
        me, foe = b.sides[s], b.sides[1 - s]

        def can_throw(side):
            return any(c.energy <= side.mon.energy for c in side.mon.charged)

        return {"e": me.mon.energy, "fe": foe.mon.energy, "ft": can_throw(foe), "mt": can_throw(me),
                "hp": round(me.mon.hp / me.mon.max_hp, 3), "fhp": round(foe.mon.hp / foe.mon.max_hp, 3),
                "sh": me.shields, "fsh": foe.shields, "timer": me.switch_timer, "left": me.remaining(),
                "fleft": foe.remaining(), "mon": me.mon.species.id, "foe": foe.mon.species.id}

    def act(self, view):
        a = self.inner.act(view)
        self.decisions.append({"t": view.turn, "k": "pause" if view.pause else "act", "v": list(a),
                               "legal": sorted({x[0] for x in view.legal_actions()}), **self._state(view.side)})
        return a

    def shield(self, view, move):
        v = self.inner.shield(view, move)
        self.decisions.append({"t": view.turn, "k": "shield", "v": bool(v), "move": move.id, **self._state(view.side)})
        return v

    def replace(self, view):
        i = self.inner.replace(view)
        self.decisions.append({"t": view.turn, "k": "replace", "v": view.me.mons[i].species.id, **self._state(view.side)})
        return i


def game(job):
    a, b, k, rollouts, seed_base = job
    from mango_pomdp import gamedata
    from mango_pomdp.battle import Battle
    from mango_pomdp.match import build_team
    from mango_pomdp.team_prior import TeamPrior
    if not _cache:
        gd = gamedata.use("mega_great_league")
        _cache.update(gd=gd, prior=TeamPrior(gd))
    gd, prior = _cache["gd"], _cache["prior"]
    rng = random.Random(seed_base + k)   # as experiments.round_robin.game
    i, j = rng.sample(gd.team_pool("pvpoke"), 2)
    seeds = [rng.randrange(1 << 30) for _ in range(3)]
    out = []
    for swap in (False, True):
        ta, tb = (j, i) if swap else (i, j)
        lists = [[t for x, t in enumerate(gd.teams) if t.source == "pvpoke" and x != h] for h in (ta, tb)]
        ref = [None]
        pa = Recorder(make(a, gd, prior, seeds[0], rollouts, lists[0]), ref)
        pb = Recorder(make(b, gd, prior, seeds[1], rollouts, lists[1]), ref)
        battle = Battle([build_team(gd, list(gd.teams[ta].spec)), build_team(gd, list(gd.teams[tb].spec))], seed=seeds[2])
        ref[0] = battle
        for side, p in enumerate((pa, pb)):   # as mango_pomdp.match.play
            if hasattr(p, "start"):
                p.start(side)
        observers = [p for p in (pa, pb) if hasattr(p, "observe")]
        for o in observers:
            o.observe(battle.log)
        battle.play([pa, pb], observers)
        events = [{"t": e.turn, "s": e.side, "k": e.kind, "sp": e.species, "m": e.move.id if e.move else None,
                   **({x: e.info[x] for x in ("shielded", "damage", "switch", "free") if x in e.info})}
                  for e in battle.log if e.kind != "fast"]
        out.append({"a": a, "b": b, "pair": k, "swap": swap, "score_a": {0: 1.0, -1: 0.5, 1: 0.0}[battle.winner],
                    "turns": battle.turn, "decisions": [pa.decisions, pb.decisions], "events": events})
    return out


def replay() -> None:
    src = json.load(open(results_path(SOURCE)))
    jobs = [(bot, x, k, src["rollouts"], src["seed_base"]) for bot in (A, B) for x in OPPONENTS for k in range(src["pairs"])]
    random.Random(1).shuffle(jobs)
    games, t = [], time.time()
    with ProcessPoolExecutor(int(os.environ.get("WORKERS", os.cpu_count() or 8))) as pool:
        for n, f in enumerate(as_completed([pool.submit(game, j) for j in jobs]), 1):
            games += f.result()
            if n % 100 == 0:
                print(f"{n}/{len(jobs)} pairs ({time.time() - t:.0f}s)", flush=True)
    json.dump({"source": SOURCE, "games": games}, open(results_path(OUT), "w"))
    print(f"done: {len(games)} games ({time.time() - t:.0f}s) -> {results_path(OUT)}")


def _act_class(d) -> str:
    kind = d["v"][0]
    if d["k"] == "pause":
        return "switch" if kind == "switch" else "stay"
    return {"fast": "fast", "charged": "throw", "switch": "switch", "wait": "wait"}[kind]


def divergence(ga, gb):
    """The first decision where the two bots' games differ: (index, pomcp-list-both's, -all's), or None."""
    da, db = ga["decisions"][0], gb["decisions"][0]
    for n, (x, y) in enumerate(zip(da, db)):
        if (x["t"], x["k"]) != (y["t"], y["k"]):
            return n, x, y, "desync"
        if x["v"] != y["v"]:
            return n, x, y, None
    return None


def label(x, y) -> str:
    """What the first different decision was, from pomcp-list-both's choice to -all's."""
    if x["k"] == "shield":
        return "shield: -all shields" if y["v"] else "shield: -all takes it"
    if x["k"] == "replace":
        return "pick after a faint: a different Pokémon"
    cx, cy = _act_class(x), _act_class(y)
    where = "pause" if x["k"] == "pause" else "turn"
    if cx == cy:
        return {"throw": f"{where}: a different charged move", "switch": f"{where}: switch to a different Pokémon"}[cx]
    return f"{where}: {cx} → {cy}"


GROUPS = [   # the labels above, grouped for the bridge from pomcp-list-both's score to -all's
    ("only pomcp-list-both makes a paid switch", ("turn: switch → fast", "turn: switch → throw", "turn: switch → wait")),
    ("only -all makes a paid switch", ("turn: fast → switch", "turn: wait → switch", "turn: throw → switch")),
    ("a paid switch to a different Pokémon", ("turn: switch to a different Pokémon",)),
    ("whether and which charged move to throw", ("turn: throw → fast", "turn: fast → throw", "turn: a different charged move",
                                                 "turn: wait → throw", "turn: throw → wait")),
    ("waiting", ("turn: fast → wait", "turn: wait → fast")),
    ("the free switch in the pause", ("pause: stay → switch", "pause: switch → stay", "pause: switch to a different Pokémon")),
    ("shields", ("shield: -all shields", "shield: -all takes it")),
    ("the pick after a faint", ("pick after a faint: a different Pokémon",)),
    ("never differ", ("no different decision",)),
]


def _switched(g, t0, side, window) -> bool:
    """Whether `side` made any switch (paid or free) in the `window` turns after turn t0."""
    return any(x["k"] in ("act", "pause") and x["v"][0] == "switch" and t0 <= x["t"] <= t0 + window
               and not (x["k"] == "act" and x["t"] == t0) for x in g["decisions"][side])


def report() -> None:
    d = json.load(open(results_path(OUT)))
    src = json.load(open(results_path(SOURCE)))
    saved = {(g["a"], g["b"], g["pair"], g["team_a"]): g for g in src["games"]}
    from mango_pomdp import gamedata
    gd = gamedata.use("mega_great_league")
    games = {}
    bad = 0
    for g in d["games"]:
        rng = random.Random(src["seed_base"] + g["pair"])
        i, j = rng.sample(gd.team_pool("pvpoke"), 2)
        ta = j if g["swap"] else i
        s = saved[(g["a"], g["b"], g["pair"], ta)]
        bad += (s["score_a"], s["turns"]) != (g["score_a"], g["turns"])
        games[(g["a"], g["b"], g["pair"], g["swap"])] = g
    print(f"{len(d['games'])} games replayed; {bad} don't match the saved result\n")

    # The split of the score difference by the first different decision.
    rows = defaultdict(list)    # label -> [(opponent, -all minus both)]
    firsts = defaultdict(list)  # label -> [(both's first different decision, both's game, -all's game)]
    same, desync = 0, 0
    for x in OPPONENTS:
        for k in range(src["pairs"]):
            for swap in (False, True):
                ga, gb = games.get((A, x, k, swap)), games.get((B, x, k, swap))
                if ga is None or gb is None:
                    continue
                dv = divergence(ga, gb)
                diff = gb["score_a"] - ga["score_a"]
                if dv is None:
                    same += 1
                    rows["no different decision"].append((x, diff))
                    continue
                n, dx, dy, flag = dv
                if flag:
                    desync += 1
                rows[label(dx, dy)].append((x, diff))
                firsts[label(dx, dy)].append((dx, ga, gb))
    total = sum(len(v) for v in rows.values())
    print(f"{total} pairs of games (both bots against the same opponent, same teams and seeds); "
          f"{same} never differ; {desync} where the decisions fall out of step (a bug if not 0)")
    print("Split by the first decision where they differ: how often, the score change from pomcp-list-both "
          "to -all in those games, and its share of the total change (per game):\n")
    overall = sum(v for r in rows.values() for _, v in r)
    print(f"  {'first different decision':<44} {'games':>5}  {'change per game':>16}  {'share of total':>14}")
    for lab, r in sorted(rows.items(), key=lambda kv: -abs(sum(v for _, v in kv[1]))):
        m, se = stat(v for _, v in r) if len(r) > 1 else (r[0][1], 0.0)
        print(f"  {lab:<44} {len(r):>5}  {m:+7.3f} ± {se:.3f}  {sum(v for _, v in r) / total:+14.3f}")
    print(f"  {'total':<44} {total:>5}  {'':>16}  {overall / total:+14.3f}")

    print("\nThe same, grouped:")
    for name, labs in GROUPS:
        r = [v for lab in labs for _, v in rows.get(lab, [])]
        m, se = stat(r) if len(r) > 1 else (0.0, 0.0)
        print(f"  {name:<44} {len(r):>5}  {m:+7.3f} ± {se:.3f}  {sum(r) / total:+14.3f}")
    base = stat(games[(A, x, k, s)]["score_a"] for x in OPPONENTS for k in range(src["pairs"]) for s in (False, True))[0]
    print(f"  pomcp-list-both's score in these games {base:.3f}, -all's {base + overall / total:.3f}")

    # The biggest group: when pomcp-list-both switched and -all didn't, and what the opponent did next.
    sw = [f for lab in GROUPS[0][1] for f in firsts.get(lab, [])]
    lead = sum(dx["t"] <= 2 for dx, _, _ in sw)
    print(f"\nOnly pomcp-list-both switched, {len(sw)} games: {lead} of them on turn 0 to 2 (switching its lead).")
    print(f"  score in those games: pomcp-list-both {stat(ga['score_a'] for _, ga, _ in sw)[0]:.3f}, "
          f"-all {stat(gb['score_a'] for _, _, gb in sw)[0]:.3f}")
    for window in (2, 6):
        a = sum(_switched(ga, dx["t"], 1, window) for dx, ga, _ in sw) / len(sw)
        b = sum(_switched(gb, dx["t"], 1, window) for dx, _, gb in sw) / len(sw)
        print(f"  the opponent switched within {window} turns: {a:.2f} of the games after pomcp-list-both's switch, "
              f"{b:.2f} in -all's games, where it stayed in")
    for x in OPPONENTS:
        r = [gb["score_a"] - ga["score_a"] for dx, ga, gb in sw if ga["b"] == x]
        print(f"  against {x:<24} {len(r):>4} games, change {stat(r)[0]:+.3f} ± {stat(r)[1]:.3f}")

    # How each bot and its opponents play, across all these games.
    print("\nHow they play, per game (each bot's own decisions, and its opponents' against it):")
    keys = ("paid switches", "free switches in the pause", "pause chances", "waits", "charged moves",
            "of them shielded", "shields used", "picks after a faint")
    for bot in (A, B):
        for who, s in (("itself", 0), ("its opponents", 1)):
            c, n = Counter(), 0
            for (a, x, k, swap), g in games.items():
                if a != bot:
                    continue
                n += 1
                ds = g["decisions"][s]
                c["pause chances"] += sum(d["k"] == "pause" for d in ds)
                c["free switches in the pause"] += sum(d["k"] == "pause" and d["v"][0] == "switch" for d in ds)
                c["paid switches"] += sum(d["k"] == "act" and d["v"][0] == "switch" for d in ds)
                c["waits"] += sum(d["k"] == "act" and d["v"][0] == "wait" for d in ds)
                c["picks after a faint"] += sum(d["k"] == "replace" for d in ds)
                c["shields used"] += sum(d["k"] == "shield" and d["v"] for d in ds)
                ch = [e for e in g["events"] if e["k"] == "charged" and e["s"] == s]
                c["charged moves"] += len(ch)
                c["of them shielded"] += sum(bool(e.get("shielded")) for e in ch)
            print(f"  {bot + ', ' + who:<36} " + "  ".join(f"{key} {c[key] / n:.2f}" for key in keys))


if __name__ == "__main__":
    report() if sys.argv[1:] == ["report"] else replay()
