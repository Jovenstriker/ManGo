"""Watch the bot play one 3v3 battle, narrated from its side: what it sees, the energy it counts, and
what it believes is on the opponent's bench.

    python3 run_bot.py                                    # the bot against a baiter, two random top teams
    python3 run_bot.py --opponent planner-list --seed 7   # against another planner, a battle you can replay
    python3 run_bot.py --bot-team "#3" --their-team "#10" --rollouts 48   # half the thinking

Teams are PvPoke's top Mega Great League teams, by their number in data/mega_great_league_top_teams.csv
("#1" is the first). Any player name from mango_pomdp/match.py works for --bot and --opponent, and so
does the path to your own bot's file (see example_bot.py):

    python3 run_bot.py --opponent my_bot.py
"""
from __future__ import annotations

import argparse
import random

from experiments.top_teams import label, short, team_index
from mango_pomdp import gamedata
from mango_pomdp.match import PLAYERS, make_player, play, valid_player
from mango_pomdp.team_prior import TeamPrior

BOT = "pomcp-list-both-all:z_switch=2"


def player_name(text: str) -> str:
    if not valid_player(text):
        if text.endswith(".py"):
            raise argparse.ArgumentTypeError(f"no file {text!r}")
        raise argparse.ArgumentTypeError(f"unknown player {text!r}; pick from {', '.join(PLAYERS)}, or a bot's .py file")
    return text


def narrate(gd, bot, events) -> None:
    """Print what happened this turn, and after their Pokémon comes in or throws, what the bot believes."""
    for e in events:
        who = "bot " if e.side == bot.side else "them"
        name = gd.species[e.species].name
        if e.kind == "enter":
            print(f"{e.turn / 2:6.1f}s  {who}  {name} comes in")
        elif e.kind == "charged":
            shield = " (shielded)" if e.info.get("shielded") else ""
            print(f"{e.turn / 2:6.1f}s  {who}  {name}: {e.move.name}, {e.info.get('damage', 0)} damage{shield}")
        elif e.kind == "faint":
            print(f"{e.turn / 2:6.1f}s  {who}  {name} faints")
        else:
            continue
        if e.side != bot.side and e.kind != "faint" and hasattr(bot, "belief"):   # your own bot has none to show
            b = bot.belief
            energy = ", ".join(f"{gd.species[s].name} {n}" for s, n in b.counter.energy.items())
            print(f"{'':16}the bot counts their energy: {energy or 'none yet'}")
            unseen = b.unseen_posterior()[:3]
            if unseen:
                print(f"{'':16}the chance each is on their bench: "
                      + ", ".join(f"{gd.species[s].name} {p:.0%}" for s, p in unseen))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bot", type=player_name, default=BOT, help=f"the narrated player (default {BOT})")
    ap.add_argument("--opponent", type=player_name, default="baiter", help="who it plays (default baiter)")
    ap.add_argument("--rollouts", type=int, default=96, help="how hard both planners think (default 96)")
    ap.add_argument("--bot-team", help='the bot\'s team, e.g. "#3" (default: a random top team)')
    ap.add_argument("--their-team", help='the opponent\'s team (default: another random top team)')
    ap.add_argument("--seed", type=int, default=None, help="the same seed replays the same battle")
    args = ap.parse_args(argv)

    seed = random.randrange(1 << 30) if args.seed is None else args.seed
    rng = random.Random(seed)
    gd = gamedata.use("mega_great_league")
    prior = TeamPrior(gd)
    pool = gd.team_pool("pvpoke")
    a = team_index(gd, args.bot_team) if args.bot_team else rng.choice(pool)
    b = team_index(gd, args.their_team) if args.their_team else rng.choice([k for k in pool if k != a])

    def player(name, own, k):
        others = [gd.teams[j] for j in pool if j != own]   # the teams it expects the other side to pick from
        return make_player(name, gd, prior, rng.randrange(1 << 30) + k, rollouts=args.rollouts, teams=others)

    bot, foe = player(args.bot, a, 0), player(args.opponent, b, 1)
    print(f"bot  ({args.bot}, {args.rollouts} rollouts): {label(gd, a)} {short(gd, gd.teams[a])}")
    print(f"them ({args.opponent}): {label(gd, b)} {short(gd, gd.teams[b])}")
    print(f"seed {seed}\n")
    update = bot.observe
    bot.observe = lambda events: (update(events), narrate(gd, bot, events))   # after its belief takes them in
    battle = play(gd, [list(gd.teams[a].spec), list(gd.teams[b].spec)], [bot, foe], seed=seed)
    result = {0: "The bot wins", 1: "The bot loses", -1: "A tie"}[battle.winner]
    print(f"\n{result}.")


if __name__ == "__main__":
    main()
