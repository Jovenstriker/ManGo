"""Our 1v1 players against the DQN agent of github.com/elbyswim/go-battle-league-simulator ("Pokemon Go Battle
League Simulator RL Agent", 2022), in that project's setting: 1v1, fixed movesets, no shields, no switching.

The project ships no trained weights, so this trains its agent with its own code, in its own battle model:
q_learning.QLearning.buffer_learn with main.py's settings (16 hidden units, batch 256, learning rate 1e-5, weight
decay 1e-7, torch seed 0; numpy and random seeded here too), against the random opponent main.py trains against,
on the Pokémon in its pokemon.csv with random moves. main.py runs 200 episodes; --episodes adds longer runs.

Then the agent plays in our engine. On each free turn it gets the 12 numbers it was trained on: for each side,
HP, energy, turns until it can act, and the damage of its fast move and each charged move against the other
(all divided by 200). It plays the legal action with the highest Q-value: wait, fast move, charged move 1 or 2.
Its battle model is simpler than the game (no types or STAB; damage, energy and turns otherwise as here), so the
damage numbers it sees here include types and STAB.

It plays the top N Great League Pokémon with PvPoke's recommended movesets (one form per species), every pair
from both seats, at 0 shields, against:
  solved       the exact 1v1 solution (duel.py), which our bots play whenever one Pokémon is left on each side
  nuker        our heuristics (policies.py)
  baiter
  random
  PVP_ADVANCE  GoBattleSim's policy (experiments.vs_gobattlesim)
For scale, each of those also plays the solved player.

The project has no license, so none of it is copied here: clone it and pass its folder.

    git clone https://github.com/elbyswim/go-battle-league-simulator
    cd POMDP && python3 -m experiments.vs_rl_agent --repo path/to/go-battle-league-simulator --episodes 200 20000
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

from mango_pomdp.battle import CHARGED, FAST, WAIT, View
from mango_pomdp.duel import DuelPlayer, Fighter, make_duel, play_out
from mango_pomdp.gamedata import MAX_ENERGY, Move, damage, load
from mango_pomdp.policies import Heuristic, RandomPlayer

from .vs_gobattlesim import GbsAdvance, pool_of, rating

OUT = Path(__file__).resolve().parents[1] / "data" / "local" / "vs_rl_agent.jsonl"
SHIELDS = (0, 0)


def train(repo: Path, episodes: int, seed: int = 0):
    """The project's agent, trained by its own buffer_learn, as main.py does it."""
    import numpy as np
    import pandas as pd
    import torch
    sys.path.insert(0, str(repo))
    from q_learning import QLearning   # the project's modules
    from utils.pokemon import Pokemon

    pokemon = pd.read_csv(repo / "pokemon.csv")
    fast = pd.read_csv(repo / "fastmoves.csv")
    charged = pd.read_csv(repo / "chargedmoves.csv")
    torch.manual_seed(seed)
    np.random.seed(seed)
    random.seed(seed)
    agent = QLearning(hidden_size=16, batch_size=256, lr=1e-5, weight_decay=1e-7)
    t = time.time()
    agent.buffer_learn(pokemon.iloc[:10], fast, charged, Pokemon, episodes)
    print(f"trained {episodes} episodes in {time.time() - t:.0f}s", file=sys.stderr)
    return agent


def own_check(repo: Path, agent, battles: int = 1000, seed: int = 1) -> dict:
    """In the project's own battle model: the agent against its random opponent and its charged-move-first one,
    on its own Pokémon with random moves (QLearning.initialize_pokemon), as main.py's simulate_battle plays."""
    import numpy as np
    import pandas as pd
    import torch
    from utils.battle import Battle
    from utils.pokemon import PokemonChargedAttack, PokemonRandomAction

    pokemon = pd.read_csv(repo / "pokemon.csv")
    fast = pd.read_csv(repo / "fastmoves.csv")
    charged = pd.read_csv(repo / "chargedmoves.csv")
    np.random.seed(seed)
    out = {}
    for name, cls in (("random", PokemonRandomAction), ("charged first", PokemonChargedAttack)):
        wins = 0
        for _ in range(battles):
            p1, p2 = agent.initialize_pokemon(pokemon.iloc[:10], fast, charged, cls)
            b = Battle(p1, p2)
            for _ in range(1000):
                if b.done():
                    break
                a1 = agent.select_action(*b.get_state(), p1, 0)
                b.update(a1, torch.arange(4).reshape(1, 4)[p2.get_actions()][0].item())
            wins += b.win()
        out[name] = wins / battles
    return out


class DQNPlayer:
    """The trained agent in our engine (see the module docstring for what it sees)."""

    def __init__(self, agent):
        self.agent = agent
        self.foe_energy = 0

    def start(self, side: int) -> None:
        self.side = side

    def observe(self, events) -> None:   # their energy, counted from what both players see
        for e in events:
            if e.side != self.side and e.kind == "fast":
                self.foe_energy = min(MAX_ENERGY, self.foe_energy + e.move.energy_gain)
            elif e.side != self.side and e.kind == "charged":
                self.foe_energy -= e.move.energy

    @staticmethod
    def features(mon, hp, energy, wait, foe, foe_def_stage) -> list[float]:
        def dmg(m: Move) -> int:
            return damage(m, mon.species, foe.species, mon.atk_stage, foe_def_stage)
        return [hp, energy, wait, dmg(mon.fast), *(dmg(c) for c in mon.charged)]

    def act(self, view: View) -> tuple[str, int]:
        import torch
        me, foe = view.mon, view._b.sides[1 - view.side].mon   # foe: species, moves and stages, all on screen
        mine = self.features(me, me.hp, me.energy, max(0, view.me.busy_until - view.turn), foe, foe.def_stage)
        theirs = self.features(foe, view.foe_hp, self.foe_energy, view.foe_timer[0], me, me.def_stage)
        x1 = torch.tensor([mine], dtype=torch.float32) / 200
        x2 = torch.tensor([theirs], dtype=torch.float32) / 200
        with torch.no_grad():
            q = self.agent.dqn(x1, x2)[0].tolist()
        legal = {0: WAIT, 1: FAST}
        for i, c in enumerate(me.charged):
            if me.energy >= c.energy:
                legal[2 + i] = CHARGED(i)
        return legal[max(legal, key=lambda a: q[a])]

    def shield(self, view: View, move: Move) -> bool:
        return False

    def replace(self, view: View) -> int:
        return view.me.bench()[0]


def score_of(battle, seat: int) -> float:
    w = battle.winner
    return 0.5 if w in (None, -1) else float(w == seat)


def evaluate(gd, pool, players: dict, rows: list, label: str):
    """The pairs `matchups` lists, every pool pair from both seats. `players`: name -> maker(duel, seed)."""
    res: dict[tuple[str, str], list] = {}
    for i, sa in enumerate(pool):
        for sb in pool[i + 1:]:
            a, b = Fighter.of(gd, sa.id), Fighter.of(gd, sb.id)
            duel = make_duel(a, b)
            duel.value(duel.start(SHIELDS))
            for me, foe in matchups(players):
                for seat in (0, 1):
                    p = [players[me](duel, 1), players[foe](duel, 2)]
                    if seat == 1:
                        p.reverse()
                    battle = play_out(duel, SHIELDS, p, seed=1)
                    r = rating(battle, a, b)
                    r = r if seat == 0 else 1000 - r
                    s = score_of(battle, seat)
                    res.setdefault((me, foe), []).append((s, r))
                    rows.append({"agent": label, "a": sa.id, "b": sb.id, "seat": seat, "player": me, "opponent": foe,
                                 "score": s, "rating": r})
    return res


def matchups(players: dict) -> list[tuple[str, str]]:
    dqns = [n for n in players if n.startswith("DQN")]
    others = [n for n in players if not n.startswith("DQN")]
    pairs = [(o, d) for d in dqns for o in others] + [(o, "solved") for o in others if o != "solved"]
    pairs += [(d, "solved") for d in dqns]
    return pairs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, type=Path, help="a clone of elbyswim/go-battle-league-simulator")
    ap.add_argument("--episodes", nargs="+", type=int, default=[200])
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    gd = load()
    pool = pool_of(gd, args.top)
    players = {"solved": lambda duel, s: DuelPlayer(duel, s),
               "nuker": lambda duel, s: Heuristic("nuker", eps=0, seed=s, switches=False),
               "baiter": lambda duel, s: Heuristic("baiter", eps=0, seed=s, switches=False),
               "random": lambda duel, s: RandomPlayer(seed=s),
               "PVP_ADVANCE": lambda duel, s: GbsAdvance()}
    for n in args.episodes:
        agent = train(args.repo.resolve(), n)
        own = own_check(args.repo.resolve(), agent)
        print(f"DQN after {n} episodes, in its own battle model: wins {100 * own['random']:.0f}% against its random "
              f"opponent, {100 * own['charged first']:.0f}% against its charged-move-first one")
        players[f"DQN-{n}"] = (lambda ag: (lambda duel, s: DQNPlayer(ag)))(agent)
    rows: list = []
    res = evaluate(gd, pool, players, rows, "+".join(map(str, args.episodes)))
    print(f"\nIn our engine: top {len(pool)} Great League Pokémon, recommended movesets, every pair from both seats, "
          f"no shields.\n")
    print(f"  {'player':12s} {'opponent':12s} {'battles':>7s} {'win rate':>9s} {'avg rating':>10s}")
    for (me, foe), v in res.items():
        n = len(v)
        print(f"  {me:12s} {foe:12s} {n:7d} {100 * sum(s for s, _ in v) / n:8.1f}% {sum(r for _, r in v) / n:10.0f}")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print(f"-> {args.out}")


if __name__ == "__main__":
    main()
