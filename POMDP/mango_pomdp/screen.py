"""The opponent's HP as the screen shows it: a bar, not a number.

In the game you see the opponent's HP as a bar, and you don't know their Pokémon's IVs, so you don't
know their exact stats either. `HPBar` wraps a player so it gets only that: a `BarView` where their
HP is read off the bar and put in the units of the data's default stats, and events where every
number about their HP comes from the bar too. Everyone's stats in the battle itself can then differ
from the data's (as a real opponent's would) without the player finding out from the numbers.

The bar has `steps` steps (50: 2% of max HP each). A Pokémon above zero always shows at least one
step, and a full bar shows full HP. A part-full bar shows the middle of its step: with their max HP
taken from the data, which is all a player can go by, the HP a step stands for is
(step − ½) / steps × the data's max HP.

Only the opponent's side is hidden this way. Your own Pokémon's HP and stats are yours to know.
"""
from __future__ import annotations

import math

from .battle import Event, View


def bar_step(hp: int, max_hp: int, steps: int) -> int:
    """How many of the bar's steps show: 0 only at 0 HP."""
    return 0 if hp <= 0 else min(steps, math.ceil(hp * steps / max_hp))


def shown_hp(hp: int, max_hp: int, data_hp: int, steps: int) -> int:
    """The HP a player reads off the bar, in the units of the data's max HP (`data_hp`)."""
    if hp <= 0:
        return 0
    if hp >= max_hp:
        return data_hp
    return max(1, min(data_hp - 1, round((bar_step(hp, max_hp, steps) - 0.5) * data_hp / steps)))


class BarView(View):
    """A View with the opponent's HP read off the bar and their stats as the data has them."""
    __slots__ = ("gd", "steps")

    def __init__(self, battle, side: int, gd, steps: int):
        super().__init__(battle, side)
        self.gd, self.steps = gd, steps

    def _shown(self, m) -> int:
        return shown_hp(m.hp, m.max_hp, self.gd.species[m.species.id].hp, self.steps)

    @property
    def foe_species(self):
        return self.gd.species[self._b.sides[1 - self.side].mon.species.id]

    @property
    def foe_hp(self) -> int:
        return self._shown(self._b.sides[1 - self.side].mon)

    def foe_hp_of(self, species_id: str) -> int | None:
        for m in self._b.sides[1 - self.side].mons:
            if m.species.id == species_id:
                return self._shown(m)
        return None


def screen_events(events: list[Event], me: int, battle, gd, steps: int) -> list[Event]:
    """The events as side `me` sees them: the opponent's HP in each read off the bar (in the data's
    units), and the damage of a hit on them as the bar moved. Damage they dealt you is yours to see;
    what a shielded hit of theirs would have done is put at the data's attack."""
    foe = battle.sides[1 - me]
    out = []
    for e in events:
        if e.kind not in ("fast", "charged", "gulp"):
            out.append(e)
            continue
        info = dict(e.info)
        if e.side == me:   # your hit on them
            m = next(x for x in foe.mons if x.species.id == info["target"])
            data_hp = gd.species[m.species.id].hp
            before = shown_hp(info["target_hp"], m.max_hp, data_hp, steps)
            after = shown_hp(info["target_hp"] - info["damage"], m.max_hp, data_hp, steps)
            info["target_hp"], info["damage"] = before, before - after
            for k in ("full_damage", "worst_damage"):
                if k in info:
                    info[k] = max(1, round(info[k] * data_hp / m.max_hp))
        else:              # their hit on you
            m = next(x for x in foe.mons if x.species.id == e.species)
            data = gd.species[m.species.id]
            if "attacker_hp" in info:
                info["attacker_hp"] = shown_hp(info["attacker_hp"], m.max_hp, data.hp, steps)
            if info.get("shielded"):
                for k in ("full_damage", "worst_damage"):
                    if k in info:
                        info[k] = max(1, round(info[k] * data.atk / m.species.atk))
        out.append(Event(e.turn, e.side, e.kind, e.species, e.move, info))
    return out


class HPBar:
    """A player that sees the opponent's HP only as a bar of `steps` steps (see the module)."""

    def __init__(self, inner, gd, steps: int = 50):
        self.inner, self.gd, self.steps = inner, gd, steps
        self.battle = None

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _view(self, view: View) -> BarView:
        self.battle = view._b
        return BarView(view._b, view.side, self.gd, self.steps)

    def start(self, side: int) -> None:
        if hasattr(self.inner, "start"):
            self.inner.start(side)

    def act(self, view):
        return self.inner.act(self._view(view))

    def shield(self, view, move):
        return self.inner.shield(self._view(view), move)

    def replace(self, view):
        return self.inner.replace(self._view(view))

    def before_turn(self, view) -> None:
        if hasattr(self.inner, "before_turn"):
            self.inner.before_turn(self._view(view))

    def ponder(self, view, seconds: float):
        return self.inner.ponder(self._view(view), seconds)

    def observe(self, events) -> None:
        if not hasattr(self.inner, "observe"):
            return
        if self.battle is None and any(e.kind in ("fast", "charged", "gulp") for e in events):
            raise RuntimeError("HPBar: set .battle before hits are observed")
        self.inner.observe(screen_events(events, self.inner.side, self.battle, self.gd, self.steps)
                           if self.battle is not None else events)
