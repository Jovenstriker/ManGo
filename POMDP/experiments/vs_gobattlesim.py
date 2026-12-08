"""Our engine against GoBattleSim (github.com/biowpn/GoBattleSim-Engine), a separate open-source simulator,
on the same 1v1s.

GoBattleSim's PvP is a 1v1 between two players with a hand-written policy, PVP_ADVANCE (src/PvPStrategy.cpp):
  • a fast move that knocks the opponent out comes first;
  • with the energy for its better move (more damage per energy), it throws its cheaper move instead while
    the opponent has a shield (a bait), else the better one;
  • with only the cheaper move affordable, it throws it if that knocks the opponent out or the opponent's
    next fast move would knock it out; otherwise it fast moves;
  • it shields every charged move while it has shields.

Two experiments:
  mechanics  Every pair of the top N Great League Pokémon (PvPoke's recommended movesets, one form per
             species), at 0, 1 and 2 shields each. Both sides play PVP_ADVANCE, once in GoBattleSim and
             once in our engine (GbsAdvance below is a line-by-line port). Both get the same stats and
             move numbers, and only what both engines model: no form changes (GoBattleSim has no Disguise,
             Gulp Missile or Hunger Switch) and no dice (a stat change with a chance below 100% is left
             out in both). It reports how often the winner and the winner's HP left agree, and how many
             of the HP differences one known difference explains:
               GoBattleSim deals a fast move's damage the turn it starts; PvPoke and our engine deal it on
               its last turn. So when a charged move knocks out a Pokémon partway through its fast move,
               that fast move never lands in PvPoke or ours (PvPoke's "floating" fast move, canceled), but
               it already has in GoBattleSim, and the winner ends with that much less HP there.
  play       The solved player (duel.py, the exact 1v1 solution our bots play whenever one Pokémon is left
             on each side) and our baiter heuristic against PVP_ADVANCE, in our engine, from both seats.

GoBattleSim is GPL-3 and isn't copied here: build it from its own repository and pass the binary.

    git clone https://github.com/biowpn/GoBattleSim-Engine && cd GoBattleSim-Engine
    mkdir build && cd build && cmake -DCMAKE_BUILD_TYPE=Release .. && make gbs
    cd POMDP && python3 -m experiments.vs_gobattlesim --gbs path/to/build/gbs --gm path/to/setting/GBS.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path

from mango_pomdp.battle import CHARGED, FAST, Battle, View
from mango_pomdp.duel import DuelPlayer, Fighter, make_duel, play_out
from mango_pomdp.gamedata import Move, damage, load
from mango_pomdp.policies import Heuristic

OUT = Path(__file__).resolve().parents[1] / "data" / "local" / "vs_gobattlesim.jsonl"


class GbsAdvance:
    """GoBattleSim's PVP_ADVANCE (pvp_advance_on_free in src/PvPStrategy.cpp), in our engine.
    Like GoBattleSim's, it knows the opponent's fast move: a 1v1 with both movesets known."""

    def act(self, view: View) -> tuple[str, int]:
        me, foe = view.mon, view._b.sides[1 - view.side].mon
        a_st, d_st = me.atk_stage, foe.def_stage
        if damage(me.fast, me.species, foe.species, a_st, d_st) >= foe.hp:
            return FAST
        better, cheaper, higher_dpe, lower_cost, cheaper_ko = 0, 0, 0.0, -1, False
        for i, c in enumerate(me.charged):
            dmg = damage(c, me.species, foe.species, a_st, d_st)
            if dmg / c.energy > higher_dpe:
                higher_dpe, better = dmg / c.energy, i
            if c.energy < lower_cost or (c.energy == lower_cost and chance(c) > 0) or lower_cost < 0:
                lower_cost, cheaper, cheaper_ko = c.energy, i, dmg >= foe.hp
        if me.energy >= me.charged[better].energy:
            return CHARGED(cheaper if view.foe_shields > 0 else better)
        if me.energy >= me.charged[cheaper].energy:
            incoming = damage(foe.fast, foe.species, me.species, foe.atk_stage, me.def_stage)
            if cheaper_ko or incoming >= me.hp:
                return CHARGED(cheaper)
        return FAST

    def shield(self, view: View, move: Move) -> bool:
        return True

    def replace(self, view: View) -> int:
        return view.me.bench()[0]


def chance(m: Move) -> float:
    return m.buff_chance if (any(m.buff_self) or any(m.buff_opponent)) else 0.0


def shared(f: Fighter) -> Fighter:
    """Only what both engines model: no form change, and a stat change only where it's certain."""
    certain = tuple(c if chance(c) in (0, 1) else replace(c, buff_chance=0.0, buff_self=(0, 0), buff_opponent=(0, 0))
                    for c in f.charged)
    return Fighter(replace(f.species, ability="", form_moves=()), f.fast, certain)


def canceled(log: list, loser: int, fast_turns: int) -> int:
    """From GoBattleSim's log: the damage of the loser's last fast move if the charged move that knocked it
    out came before that move's last turn (or on it), when PvPoke and our engine would cancel it. Else 0."""
    ko = next((e for e in reversed(log) if e["type"] == "Charged"), None)
    if ko is None or ko["player"] == loser:
        return 0
    for i in range(len(log) - 1, -1, -1):
        e = log[i]
        if e["type"] == "Fast" and e["player"] == loser:
            if e["time"] <= ko["time"] <= e["time"] + fast_turns - 1:
                return next(d["value"] for d in log[i + 1:] if d["type"] == "Damage")
            return 0
    return 0


def gbs_move(m: Move) -> dict:
    d = {"name": m.id.lower(), "pokeType": m.type, "power": m.power}
    if m.is_fast:
        d.update(energy=m.energy_gain, duration=m.turns)
    else:
        d.update(energy=-m.energy, duration=0)
        if chance(m):
            d["effect"] = {"activation_chance": m.buff_chance,
                           "self_attack_stage_delta": m.buff_self[0], "self_defense_stage_delta": m.buff_self[1],
                           "target_attack_stage_delta": m.buff_opponent[0],
                           "target_defense_stage_delta": m.buff_opponent[1]}
    return d


def gbs_pokemon(f: Fighter) -> dict:
    s = f.species
    return {"name": s.id, "pokeType1": s.types[0], "pokeType2": s.types[1] if len(s.types) > 1 else "none",
            "attack": s.atk, "defense": s.def_, "maxHP": s.hp,
            "fmove": gbs_move(f.fast), "cmoves": [gbs_move(c) for c in f.charged]}


def run_gbs(gbs: str, gm: str, a: Fighter, b: Fighter, shields: int, tmp: Path) -> dict:
    inp = {"battleMode": "pvp", "timelimit": 480, "numSims": 1, "aggregation": "enum", "enableLog": True,
           "pokemon": [gbs_pokemon(a), gbs_pokemon(b)], "strategies": ["PVP_ADVANCE", "PVP_ADVANCE"],
           "numShields": [shields, shields]}
    path = tmp / "in.json"
    path.write_text(json.dumps(inp))
    out = json.loads(subprocess.run([gbs, str(path), gm], check=True, capture_output=True, text=True).stdout)[0]
    hp = [max(0, p["hp"]) for p in out["pokemon"]]
    log = out["battleLog"]
    w = winner(hp)
    lost = canceled(log, 1 - w, (a, b)[1 - w].fast.turns) if w in (0, 1) else 0
    return {"hp": hp, "turns": out["statistics"]["duration"],
            "charged": [[e["player"], e["time"]] for e in log if e["type"] == "Charged"],
            "shielded": sum(e["type"] == "Dodge" for e in log), "canceled": lost}


def run_ours(a: Fighter, b: Fighter, shields: int, seed: int) -> dict:
    battle = Battle([[a.mon()], [b.mon()]], seed=seed, shields=shields)
    battle.play([GbsAdvance(), GbsAdvance()])
    charged = [[e.side, e.turn] for e in battle.log if e.kind == "charged"]
    return {"hp": [s.mon.hp for s in battle.sides], "turns": battle.turn, "charged": charged,
            "shielded": sum(1 for e in battle.log if e.kind == "charged" and e.info.get("shielded"))}


def cmp_tie(a: Fighter, b: Fighter) -> bool:
    """Equal Attack: who goes first when both throw is a coin flip, drawn separately in each engine."""
    return a.species.cmp_atk == b.species.cmp_atk


def winner(hp) -> int:
    return 0 if hp[1] == 0 and hp[0] > 0 else 1 if hp[0] == 0 and hp[1] > 0 else -1


def rating(battle, a: Fighter, b: Fighter) -> float:
    return 500 + 500 * (battle.sides[0].mon.hp / a.species.hp - battle.sides[1].mon.hp / b.species.hp)


def pool_of(gd, top: int) -> list:
    pool, dex = [], set()
    for s in gd.ranked:
        if s.dex not in dex:
            pool.append(s)
            dex.add(s.dex)
        if len(pool) == top:
            break
    return pool


def mechanics(gd, pool, args, rows: list):
    print("Both sides play PVP_ADVANCE, in GoBattleSim and in our engine, with only what both model.\n")
    with tempfile.TemporaryDirectory() as tmp:
        for shields in args.shields:
            n = Counter()
            rest = []
            for i, sa in enumerate(pool):
                for sb in pool[i + 1:]:
                    a, b = shared(Fighter.of(gd, sa.id)), shared(Fighter.of(gd, sb.id))
                    g = run_gbs(args.gbs, args.gm, a, b, shields, Path(tmp))
                    o = run_ours(a, b, shields, seed=1)
                    w = winner(g["hp"])
                    explained = list(g["hp"])
                    if w in (0, 1):
                        explained[w] += g["canceled"]
                    n["battles"] += 1
                    n["tie"] += cmp_tie(a, b)
                    n["winner"] += w == winner(o["hp"])
                    n["throws"] += [s for s, _ in g["charged"]] == [s for s, _ in o["charged"]]
                    n["hp"] += g["hp"] == o["hp"]
                    n["explained"] += g["hp"] != o["hp"] and explained == o["hp"]
                    row = {"exp": "mechanics", "shields": shields, "a": sa.id, "b": sb.id, "cmp_tie": cmp_tie(a, b),
                           "gbs": g, "ours": o}
                    rows.append(row)
                    if explained != o["hp"]:
                        rest.append(row)
            print(f"{shields}-{shields} shields, {n['battles']} battles ({n['tie']} with a CMP tie): same winner "
                  f"{n['winner']}, same order of charged moves {n['throws']}, same HP left {n['hp']}, and "
                  f"{n['explained']} more once the canceled fast move is counted; {len(rest)} other differences.")
            for r in rest[:args.show]:
                print(f"    {r['a']:>22} vs {r['b']:<22} GoBattleSim HP {r['gbs']['hp']} "
                      f"(+{r['gbs']['canceled']} canceled), ours {r['ours']['hp']}"
                      f"{'  CMP tie' if r['cmp_tie'] else ''}")
            print()


def play(gd, pool, args, rows: list):
    print("In our engine, against PVP_ADVANCE (both seats of every matchup).\n")
    for shields in args.shields:
        sh = (shields, shields)
        res = {k: [] for k in ("solved", "baiter", "PVP_ADVANCE")}
        for i, sa in enumerate(pool):
            for sb in pool[i + 1:]:
                a, b = Fighter.of(gd, sa.id), Fighter.of(gd, sb.id)
                duel = make_duel(a, b)
                duel.value(duel.start(sh))
                for name, make in (("solved", lambda s: DuelPlayer(duel, s)),
                                   ("baiter", lambda s: Heuristic("baiter", eps=0, seed=s)),
                                   ("PVP_ADVANCE", lambda s: GbsAdvance())):
                    for seat in (0, 1):
                        players = [make(1), GbsAdvance()] if seat == 0 else [GbsAdvance(), make(2)]
                        battle = play_out(duel, sh, players, seed=1)
                        r = rating(battle, a, b)
                        r = r if seat == 0 else 1000 - r
                        w = battle.winner
                        score = 0.5 if w in (None, -1) else float(w == seat)
                        res[name].append((score, r))
                        rows.append({"exp": "play", "shields": shields, "a": sa.id, "b": sb.id, "seat": seat,
                                     "player": name, "score": score, "rating": r})
        base = {k: sum(s for s, _ in v) / len(v) for k, v in res.items()}
        print(f"{shields}-{shields} shields, {len(res['solved'])} battles each:")
        for name, v in res.items():
            n = len(v)
            print(f"  {name:12s} win rate {100 * base[name]:5.1f}%   average rating {sum(r for _, r in v) / n:5.0f}")
        print()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gbs", required=True, help="GoBattleSim-Engine's gbs binary")
    ap.add_argument("--gm", required=True, help="its setting/GBS.json (multipliers and type chart)")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--shields", nargs="+", type=int, default=[0, 1, 2])
    ap.add_argument("--show", type=int, default=8, help="battles to list where the HP differs")
    ap.add_argument("--only", choices=["mechanics", "play"])
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    gd = load()
    pool = pool_of(gd, args.top)
    rows: list = []
    if args.only != "play":
        mechanics(gd, pool, args, rows)
    if args.only != "mechanics":
        play(gd, pool, args, rows)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print(f"-> {args.out}")


if __name__ == "__main__":
    main()
