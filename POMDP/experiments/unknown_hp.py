"""Bot against bot with the opponent's HP shown only as a bar and their stats unknown, as in the game.

The data gives every Pokémon PvPoke's default stats, and until now the bot read the opponent's exact
HP. Here the opponent's Pokémon get stats of their own, as a real opponent's IVs would: attack within
±`iv` (5%) of the data's, and defense and HP that keep what a CP cap holds fixed (attack × √(defense ×
HP)), split at random within ±3%. Nobody tells the bot. It plays side 0 in one of three versions, each
on the same battles (teams, dice and the opponent's stats):

  exact  the bot as it was: their exact HP, planned on the data's stats
  bar    their HP only as a bar of `steps` steps (screen.HPBar), nothing else changed
  blur   the bar, and each round of its search draws their HP from the step shown and their attack
         and defense from within ±spread (the bar and spread settings, planner.Planner._blur)

The opponent is the regular bot, which sees everything a View shows (its own stats included).

    python3 -m experiments.unknown_hp --variant blur --pairs 25 --rollouts 96

Each pair of PvPoke top teams is played twice, sides swapped. Rows go to data/local/unknown_hp/.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import random
import time
from pathlib import Path

from experiments.arena import FORMAT, LISTED_SHARE
from mango_pomdp.battle import Battle
from mango_pomdp.gamedata import use
from mango_pomdp.match import make_player
from mango_pomdp.screen import HPBar
from mango_pomdp.team_prior import TeamPrior, build_team

OUT = Path(__file__).resolve().parent.parent / "data" / "local" / "unknown_hp"
BOT = "pomcp-list-both-all:z_switch=2"
VARIANTS = ("exact", "bar", "blur")


def own_stats(team: list, rng: random.Random, iv: float = 0.05, split: float = 0.03) -> None:
    """Gives each Pokémon of `team` stats other than the data's, the way IVs under a CP cap do."""
    for m in team:
        a = rng.uniform(1 - iv, 1 + iv)
        v = rng.uniform(-split, split)
        d, h = math.exp(v) / a, math.exp(-v) / a   # a × √(d × h) = 1
        sp = m.species
        m.species = dataclasses.replace(sp, atk=sp.atk * a, def_=sp.def_ * d, hp=max(1, round(sp.hp * h)))
        m.hp = m.species.hp


def play_unknown(gd, teams, bot, foe, seed: int, iv: float = 0.05) -> Battle:
    """One battle where side 1's Pokémon have stats of their own (drawn from `seed`)."""
    b = Battle([build_team(gd, teams[0]), build_team(gd, teams[1])], seed=seed)
    own_stats(b.sides[1].mons, random.Random(seed), iv)
    players = [bot, foe]
    for side, p in enumerate(players):
        if isinstance(p, HPBar):
            p.battle = b
        if hasattr(p, "start"):
            p.start(side)
    observers = [p for p in players if hasattr(p, "observe")]
    for o in observers:
        o.observe(b.log)
    b.play(players, observers)
    return b


def make_bot(variant: str, gd, prior, seed: int, rollouts: int, teams, steps: int, spread: float, name: str = BOT):
    if variant == "exact":
        return make_player(name, gd, prior, seed, rollouts=rollouts, teams=teams, listed_share=LISTED_SHARE)
    if variant == "bar":
        return HPBar(make_player(name, gd, prior, seed, rollouts=rollouts, teams=teams, listed_share=LISTED_SHARE),
                     gd, steps)
    sep = "," if ":" in name else ":"
    blurred = f"{name}{sep}bar={steps},spread={spread}"
    return HPBar(make_player(blurred, gd, prior, seed, rollouts=rollouts, teams=teams, listed_share=LISTED_SHARE),
                 gd, steps)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variant", choices=VARIANTS, required=True)
    ap.add_argument("--bot", default=BOT)
    ap.add_argument("--foe", default=BOT)
    ap.add_argument("--rollouts", type=int, default=96)
    ap.add_argument("--pairs", type=int, default=25)
    ap.add_argument("--first-pair", type=int, default=0, help="skip the pairs before this one (still drawn)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--steps", type=int, default=50, help="steps in the HP bar (50: 2%% of max HP each)")
    ap.add_argument("--spread", type=float, default=0.05, help="blur: how far their attack and defense may be off")
    ap.add_argument("--iv", type=float, default=0.05, help="how far the opponent's attack is from the data's")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    gd = use(FORMAT)
    prior = TeamPrior(gd, top_n=len(gd.ranked))
    listed = [t for t in gd.teams if t.source == "pvpoke"]
    out = args.out or OUT / f"{args.variant}_r{args.rollouts}_seed{args.seed}_from{args.first_pair}.jsonl"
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
            bot = make_bot(args.variant, gd, prior, seed, args.rollouts,
                           [t for t in listed if t.spec != teams[0]], args.steps, args.spread, args.bot)
            foe = make_player(args.foe, gd, prior, seed + 1, rollouts=args.rollouts,
                              teams=[t for t in listed if t.spec != teams[1]], listed_share=LISTED_SHARE)
            t0 = time.perf_counter()
            b = play_unknown(gd, teams, bot, foe, seed, args.iv)
            row = {"pair": k, "swap": swap, "ours": ours, "theirs": theirs, "seed": seed, "variant": args.variant,
                   "bot": args.bot, "foe": args.foe, "rollouts": args.rollouts, "steps": args.steps,
                   "spread": args.spread, "iv": args.iv, "result": b.reward(0), "turns": b.turn,
                   "secs": round(time.perf_counter() - t0, 1)}
            with out.open("a") as f:
                f.write(json.dumps(row) + "\n")
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
