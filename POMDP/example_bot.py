"""An example bot, to copy and make your own. Copy this file to my_bot.py, change it, and test it:

    python3 -m experiments.head_to_head my_bot.py "pomcp-list-both-all:z_switch=2" --pairs 20 --rollouts 48
    python3 run_bot.py --opponent my_bot.py       # watch one battle against it, narrated from our bot's side

A bot is a class named Bot, made as Bot(seed). The battle calls its three methods with a View: only what
a player sees on the screen (mango_pomdp/battle.py). What a View has:

    view.mon                your active Pokémon: .species (.name, .types), .hp, .max_hp, .energy,
                            .fast and .charged (moves: .name, .type, .power, .energy, .turns)
    view.me                 your side: .mons (all three, by index), .shields, .switch_timer, .bench()
    view.foe_species        their active Pokémon's species
    view.foe_hp, view.foe_shields, view.foe_remaining, view.foe_stages (attack, defense)
    view.pause              True in the pause after a charged move, where you may switch for free
    view.legal_actions()    what you may do now
    view.turn               the turn, in half seconds

Not in a View, as in the game: their energy, their bench, and the moves they haven't used yet. Track
those from what you see, with observe() below. (view._b is the whole battle, hidden parts and all. A fair
bot doesn't read it.)

The actions, from mango_pomdp.battle: FAST, CHARGED(i) for your i-th charged move, SWITCH(i) to bring in
your i-th Pokémon, and WAIT to do nothing this turn.
"""
from __future__ import annotations

import random

from mango_pomdp.battle import CHARGED, FAST, WAIT


class Bot:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)   # use it for any randomness, so the same seed replays a battle

    def act(self, view):
        """Your Pokémon is free to act (its last fast move is done), or it's the pause after a charged
        move. Return one of view.legal_actions()."""
        if view.pause:
            return WAIT   # stay in (or return SWITCH(i) to switch for free)
        mon = view.mon
        affordable = [i for i, c in enumerate(mon.charged) if mon.energy >= c.energy]
        if not affordable:
            return FAST
        if view.foe_shields > 0:   # they have a shield left: bait it with the cheapest move
            return CHARGED(min(affordable, key=lambda i: mon.charged[i].energy))
        return CHARGED(max(affordable, key=lambda i: mon.charged[i].power))   # no shields: the strongest

    def shield(self, view) -> bool:
        """A charged move is coming at your Pokémon, and you have a shield. As in the game, you don't
        learn which move it is. Return True to shield."""
        return view.mon.hp < view.mon.max_hp / 2

    def replace(self, view) -> int:
        """Your Pokémon fainted. Return who comes in next: one of view.me.bench()."""
        return max(view.me.bench(), key=lambda i: view.me.mons[i].hp)

    # Optional:
    #
    # def start(self, side):
    #     """Called once before the battle. side is 0 or 1; events carry it."""
    #
    # def observe(self, events):
    #     """Called after each turn with what both players saw happen: a list of battle.Event, each with
    #     .turn, .side, .kind ("enter", "fast", "charged", "gulp" or "faint"), .species (an id) and
    #     .move. Count their energy from their fast moves here, as a player would."""
