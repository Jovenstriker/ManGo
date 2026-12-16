"""A 3v3 Great League battle in 0.5s turns, following PvPoke's Battle.js and its guide to fast
move registration (pvpoke.com/articles/strategy/guide-to-fast-move-registration).

Each turn:
  1. Every side whose Pokémon isn't mid fast move picks an action: a fast move, a charged move
     it has the energy for, a switch (once its 45s switch timer has run out), or waiting (doing
     nothing, so it's free again next turn). Both choose from the start-of-turn state.
  2. Switches happen first. A switch costs the turn (the incoming Pokémon acts next turn).
     The incoming Pokémon takes any fast move that lands this turn, and any charged move thrown
     this turn: switching the turn they throw "catches" it, which takes being free that turn
     (hence waiting) and predicting the throw from their counted energy.
  3. Fast moves register on their last turn (duration − 1 turns after they're used): damage to
     the opponent, energy to the user. A 1-turn move registers the turn it's used.
  4. Charged moves go first, before any fast move landing that turn, in CMP order (the higher Attack
     stat first, before any shadow bonus or buffs; a coin flip if equal; the charged events say so: info "cmp", "cmp_by", "cmp_canceled"). A charged move interrupts every fast move in progress, including one the opponent
     starts this same turn (the sneak ManGo counts), or one registering this turn: each lands
     right after the charged move, damage and energy, unless the charged move knocked its user
     out, which cancels it ("floating" fast moves in PvPoke's Battle.js). Then every cooldown
     resets, so both Pokémon act again next turn; interrupting a long fast move early grants its
     user "free" turns, and throwing on the turn it registers grants none. A Pokémon knocked out
     by the first charged move doesn't throw its own.
  5. Faints: both sides stop attacking, the fainted side picks a replacement (no switch timer).

The pause: after every turn with a charged move (either side's, shielded or not), the game
pauses before the next turn, and either side can switch then for free: a 0-turn switch. Both
choose at once, each not knowing the other's choice (`View.pause`: a bench Pokémon, or WAIT to
stay). No time passes and the Pokémon coming in plays the next turn, so a switch there costs no
turn, and both sides choose that turn's action seeing who's in. There's no pause after a turn
where a Pokémon fainted: the next turn starts with its replacement in, and neither side switches
for free. A side with its switch timer running isn't asked.

The switch timer runs down a turn at a time, and every charged move, shielded or not, takes 10
more seconds off both players' timers (the game's clock keeps running through the charged move).

Form changes, as PvPoke implements them (Battle.js), for species whose data has an "ability":
  disguise       Mimikyu: the first charged move it takes without shielding deals 1 damage. It's
                 then Busted, with −1 defense that a switch doesn't clear.
  gulp_missile   Cramorant: Dive or Surf makes it catch an Arrokuda (above half HP) or a Pikachu.
                 The next charged move that hits it unshielded makes it spit the catch back
                 instantly, even if that hit knocks it out: 15% of the attacker's max HP plus −1
                 defense (Arrokuda) or −2 attack (Pikachu). A switch drops the catch.
  hunger_switch  Morpeko: every charged move toggles Full Belly / Hangry, and Aura Wheel is
                 Electric or Dark to match. A switch resets it to Full Belly.
  stance_change  Aegislash: Shield form (low Attack, high Defense) turns to Blade form (the reverse)
                 as it throws any charged move, so the move hits with Blade's Attack, and back to
                 Shield form when it shields. Shield form's fast moves deal 1 damage and give 6
                 energy (PvPoke's AEGISLASH_CHARGE_ moves); Blade form uses the real Psycho Cut or
                 Air Slash. A switch resets it to Shield form.
  shields_down   Minior: Meteor form (low Attack, high Defense) at the start, Core form for good once
                 a hit leaves it under half HP; a switch doesn't undo it. (PvPoke's 5 s animation for
                 the change isn't modeled.)

The battle clock (4 minutes) stops during charged moves. At time-out the side with more Pokémon
left wins, then the one with more HP left.

Controllers decide for each side and only get a `View`: their own team in full, and of the
opponent only what the screen shows (active Pokémon, HP, shields, moves seen so far, Pokémon left).
Energy is never in a view; `belief.EnergyCounter` counts it the way ManGo does.
"""
from __future__ import annotations

import dataclasses
import math
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from .gamedata import MAX_ENERGY, MAX_STAGE, Move, Species, damage

if TYPE_CHECKING:
    from .gamedata import GameData

TIME_LIMIT_TURNS = 480     # 4 minutes
SWITCH_TURNS = 90          # 45 seconds (PvPoke Player.switchTime)
CHARGED_SWITCH_TURNS = 20  # 10 seconds: every charged move takes that off both switch timers, shielded or not
SHIELDS = 2

FAST = ("fast", 0)
WAIT = ("wait", 0)   # do nothing this turn and stay free, e.g. to switch the turn they throw

GULP_TRIGGERS = ("DIVE", "SURF")
# PvPoke's GULP_MISSILE_ARROKUDA / _PIKACHU: 15% of the target's max HP, then (attack, defense) stages.
GULP_POWER = 0.15
GULP_MISSILE = {"gulping": (0, -1), "gorging": (-2, 0)}


def _form_scale(sp: Species, form: str) -> tuple[float, float]:
    """A form's (attack ×, defense ×) on the species' listed stats."""
    return next(((a, d) for f, a, d in sp.form_scale if f == form), (1.0, 1.0))


def CHARGED(i: int) -> tuple[str, int]:
    return ("charged", i)


def SWITCH(i: int) -> tuple[str, int]:
    return ("switch", i)


class Mon:
    __slots__ = ("species", "fast", "charged", "hp", "energy", "atk_stage", "def_stage", "form", "native", "alt",
                 "thrown", "taken")

    def __init__(self, species: Species, fast: Move, charged: tuple[Move, ...], hp: int | None = None, energy: int = 0,
                 alt: dict[str, Move] | None = None):
        self.species = species
        self.fast = fast
        self.charged = charged
        self.hp = species.hp if hp is None else hp
        self.energy = energy
        self.atk_stage = 0
        self.def_stage = 0
        # Public, like HP: "disguised"/"busted" (Mimikyu), "gulping"/"gorging" (Cramorant), "hangry" (Morpeko),
        # "blade" (Aegislash), "meteor"/"core" (Minior).
        self.form = "disguised" if species.ability == "disguise" else ""
        self.native = (0, 0)     # stat stages the form keeps through switches
        self.alt = alt or {}     # move id -> the other form's version of it
        self.thrown = 0          # charged moves this Pokémon has thrown, and taken (shielded or not)
        self.taken = 0
        if species.ability == "shields_down":
            self.set_form("")

    @classmethod
    def build(cls, gd: GameData, species_id: str, fast: str, charged: tuple[str, ...]) -> Mon:
        sp = gd.species[species_id]
        alt = {}
        for a, b in sp.form_moves:
            if a in gd.moves and b in gd.moves:
                alt[a], alt[b] = gd.moves[b], gd.moves[a]
        return cls(sp, gd.moves[fast], tuple(gd.moves[c] for c in charged), alt=alt)

    @property
    def max_hp(self) -> int:
        return self.species.hp

    def set_form(self, form: str) -> None:
        sp = self.species
        if sp.ability == "shields_down" and form == "":   # Minior's form follows its HP
            form = "meteor" if self.hp * 2 >= self.max_hp else "core"
        if sp.ability == "hunger_switch" and (form == "hangry") != (self.form == "hangry"):
            self.charged = tuple(self.alt.get(m.id, m) for m in self.charged)
        if sp.ability == "stance_change" and (form == "blade") != (self.form == "blade"):
            self.fast = self.alt.get(self.fast.id, self.fast)
        if sp.ability == "disguise" and form == "busted" and self.form != "busted":
            self.native = (0, -1)
            self.def_stage = _clamp(self.def_stage - 1)
        if sp.form_scale:
            a0, d0 = _form_scale(sp, self.form)
            a1, d1 = _form_scale(sp, form)
            if (a0, d0) != (a1, d1):
                self.species = dataclasses.replace(sp, atk=sp.atk / a0 * a1, def_=sp.def_ / d0 * d1)
        self.form = form

    def after_hit(self) -> None:
        """Damage taken: Minior under half HP drops its shell for good (Shields Down)."""
        if self.form == "meteor" and 0 < self.hp * 2 < self.max_hp:
            self.set_form("core")

    def base_move(self, move: Move) -> Move:
        """The move as its default form knows it (Morpeko's Aura Wheel is listed as Electric,
        Aegislash's Blade-form Psycho Cut as Shield form's)."""
        return self.alt.get(move.id, move) if self.form in ("hangry", "blade") else move

    def leave(self) -> None:
        """Going to the bench: buffs reset to the form's own, and Cramorant, Morpeko and Aegislash revert."""
        if self.species.ability in ("gulp_missile", "hunger_switch", "stance_change"):
            self.set_form("")
        self.atk_stage, self.def_stage = self.native

    def clone(self) -> Mon:
        m = Mon.__new__(Mon)
        m.species, m.fast, m.charged = self.species, self.fast, self.charged
        m.hp, m.energy, m.atk_stage, m.def_stage = self.hp, self.energy, self.atk_stage, self.def_stage
        m.form, m.native, m.alt = self.form, self.native, self.alt
        m.thrown, m.taken = self.thrown, self.taken
        return m

    def __repr__(self) -> str:
        form = f", {self.form}" if self.form else ""
        return f"{self.species.name}({self.hp}/{self.max_hp} hp, {self.energy} energy{form})"


class Side:
    __slots__ = ("mons", "active", "shields", "switch_timer", "busy_until", "fast_due", "entered",
                 "last_shielded", "shielded_last")

    def __init__(self, mons: list[Mon], shields: int = SHIELDS):
        self.mons = mons
        self.active = 0
        self.shields = shields
        self.switch_timer = 0
        self.busy_until = 0   # first turn this side can act again
        self.fast_due = -1    # turn its fast move in progress lands, or -1
        self.entered = 0      # turn the active Pokémon came in
        self.last_shielded: bool | None = None   # was this side's last charged move shielded?
        self.shielded_last: bool | None = None   # did it shield the last charged move it could have?

    @property
    def mon(self) -> Mon:
        return self.mons[self.active]

    def remaining(self) -> int:
        return sum(m.hp > 0 for m in self.mons)

    def bench(self) -> list[int]:
        return [i for i, m in enumerate(self.mons) if i != self.active and m.hp > 0]

    def clone(self) -> Side:
        s = Side.__new__(Side)
        s.mons = [m.clone() for m in self.mons]
        s.active, s.shields, s.switch_timer = self.active, self.shields, self.switch_timer
        s.busy_until, s.fast_due, s.entered = self.busy_until, self.fast_due, self.entered
        s.last_shielded, s.shielded_last = self.last_shielded, self.shielded_last
        return s


@dataclass(slots=True)
class Event:
    """Something both players see happen. Never carries energy."""
    turn: int
    side: int
    kind: str                  # enter, fast, charged, gulp (Cramorant's Gulp Missile), faint
    species: str
    move: Move | None = None
    info: dict = field(default_factory=dict)


class Controller(Protocol):
    def act(self, view: View) -> tuple[str, int]: ...
    def shield(self, view: View, move: Move) -> bool: ...
    def replace(self, view: View) -> int: ...


class Battle:
    __slots__ = ("sides", "turn", "clock", "done", "winner", "rng", "seen", "log", "last_charged", "tie", "pause", "replaced")
    # Rules other engines lack, on as in the game. experiments.vs_pogo turns both off for the whole process to
    # match Solaceonx/pokemon_go's engine: no free switch after a charged move, and no waiting (a wait is a fast move).
    FREE_SWITCH = True
    WAITING = True

    def __init__(self, teams: list[list[Mon]], seed: int | None = None, shields: int = SHIELDS, log: bool = True):
        self.sides = [Side(teams[0], shields), Side(teams[1], shields)]
        self.turn = 0
        self.clock = 0
        self.last_charged = -10   # turn the last charged move landed (either side)
        # While both sides' charged moves of one turn land: their order, [(side, move id), ...], and how
        # it was settled ("attack" or "coin flip"), so a shield prompt can say who won CMP. Else None.
        self.tie: dict | None = None
        self.pause: tuple[int, ...] = ()   # in the pause after a charged move: the sides that can switch, free
        self.replaced: tuple[int, ...] = ()   # this turn: the sides whose Pokémon came in after a faint
        self.done = False
        self.winner: int | None = None   # 0, 1, or -1 for a tie
        self.rng = random.Random(seed)
        # Public knowledge: per side, species id -> moves seen so far ({"fast": Move|None, "charged": set}).
        self.seen: list[dict[str, dict]] = [{}, {}]
        self.log: list[Event] | None = [] if log else None
        for s in (0, 1):
            self._reveal(s, self.sides[s].mon.species.id)
            self._event(s, "enter", self.sides[s].mon.species.id, info={"lead": True})

    # Copies -------------------------------------------------------------------------------

    def clone(self, seed: int | None = None) -> Battle:
        b = Battle.__new__(Battle)
        b.sides = [self.sides[0].clone(), self.sides[1].clone()]
        b.turn, b.clock, b.done, b.winner = self.turn, self.clock, self.done, self.winner
        b.last_charged = self.last_charged
        b.tie = None
        b.pause, b.replaced = self.pause, self.replaced
        b.rng = random.Random(seed)
        b.seen = [{k: {"fast": v["fast"], "charged": set(v["charged"])} for k, v in d.items()} for d in self.seen]
        b.log = None
        return b

    @classmethod
    def from_sides(cls, sides: list[Side], turn: int, clock: int,
                   seen: list[dict[str, dict]], seed: int | None = None, last_charged: int = -10,
                   pause: bool = False) -> Battle:
        """`pause`: the battle is in the pause after a charged move (the sides that can switch then
        follow from their timers, benches and who just came in)."""
        b = Battle.__new__(Battle)
        b.sides = sides
        for side in sides:   # a Minior given HP under half after it was made has lost its shell
            for m in side.mons:
                m.after_hit()
        b.turn, b.clock, b.done, b.winner = turn, clock, False, None
        b.last_charged = last_charged
        b.tie = None
        b.replaced = ()
        b.pause = b._pause_sides() if pause else ()
        b.rng = random.Random(seed)
        b.seen = seen
        b.log = None
        return b

    def view(self, side: int) -> View:
        return View(self, side)

    def reward(self, side: int) -> int:
        if self.winner is None or self.winner == -1:
            return 0
        return 1 if self.winner == side else -1

    # Running ------------------------------------------------------------------------------

    def play(self, controllers: list[Controller], observers: list | None = None, max_turns: int = 10_000) -> int | None:
        while not self.done and max_turns > 0:
            start = len(self.log) if self.log is not None else 0
            pausing = bool(self.pause)   # the pause after a charged move: no turn goes by
            for o in observers or ():
                if hasattr(o, "before_turn") and not pausing:   # the start-of-turn screen, as that observer sees it
                    o.before_turn(View(self, o.side))
            self.step(controllers)
            if observers and self.log is not None:
                new = self.log[start:]
                for o in observers:
                    o.observe(new)
            if not pausing:
                max_turns -= 1
        return self.winner

    def step(self, controllers: list[Controller]) -> None:
        if self.done:
            return
        if self.pause:
            self._pause_step(controllers)
            return
        t = self.turn
        queued: list[tuple[int, int]] = []
        # Both sides choose from the start-of-turn state, so neither sees the other's choice.
        choices = [(s, controllers[s].act(View(self, s))) for s in (0, 1) if self.sides[s].busy_until <= t]
        for s, (kind, arg) in choices:
            side = self.sides[s]
            if kind == "switch" and side.switch_timer == 0 and arg in side.bench():
                self._switch_in(s, arg, timer=True)
                continue   # a switch costs the turn: the incoming Pokémon acts next turn
            if kind == "charged" and 0 <= arg < len(side.mon.charged) and side.mon.energy >= side.mon.charged[arg].energy:
                queued.append((s, arg))
            elif kind == "wait" and self.WAITING:
                side.busy_until = t + 1   # idle: free again next turn
            else:
                side.fast_due = t + side.mon.fast.turns - 1
                side.busy_until = t + side.mon.fast.turns

        cmp = None   # both threw this turn: how the order was settled
        if len(queued) == 2:
            a0, a1 = (self._attack_stat(s) for s in (0, 1))
            cmp = "coin flip" if a1 == a0 else "attack"
            if a1 > a0 or (a1 == a0 and self.rng.random() < 0.5):
                queued.reverse()
            self.tie = {"order": [(s, self.sides[s].mon.base_move(self.sides[s].mon.charged[i]).id) for s, i in queued],
                        "by": cmp}
        charged_used = False
        landed = []
        for k, (s, i) in enumerate(queued):
            mon = self.sides[s].mon
            if mon.hp <= 0 or self.sides[1 - s].mon.hp <= 0:
                continue
            start = len(self.log) if self.log is not None else 0
            used = self.land_charged(s, mon.charged[i], controllers)
            charged_used |= used
            if cmp and used and self.log is not None:
                # Mark the tie on the event, for the screen: who went first, and why.
                e = next(e for e in self.log[start:] if e.kind == "charged")
                e.info.update({"cmp": "first" if k == 0 else "second", "cmp_by": cmp})
                landed.append((k, e))
        self.tie = None
        if cmp and len(landed) == 1 and landed[0][0] == 0:
            s2, i2 = queued[1]   # the second never went off: the first knocked its Pokémon out
            mon2 = self.sides[s2].mon
            landed[0][1].info["cmp_canceled"] = mon2.base_move(mon2.charged[i2]).id
        # Fast moves registering this turn. After a charged move they've already landed, right after it.
        for s in (0, 1):
            if self.sides[s].fast_due == t:
                self._land_fast(s)

        self.handle_faints(controllers)
        self.end_turn(charged_used)

    def _pause_step(self, controllers: list[Controller]) -> None:
        """The pause after a charged move: each side in it switches (a bench Pokémon) or stays (any
        other choice), both choosing from the same state, and no time passes. The Pokémon coming
        in plays the next turn."""
        picks = [(s, controllers[s].act(View(self, s))) for s in self.pause]
        self.pause = ()
        for s, (kind, arg) in picks:
            side = self.sides[s]
            if kind == "switch" and side.switch_timer == 0 and arg in side.bench():
                self._switch_in(s, arg, timer=True, free=True)

    def _pause_sides(self) -> tuple[int, ...]:
        """Who can switch in the pause after a charged move (the turn just ended): a side with its
        switch timer run out and a Pokémon behind."""
        return tuple(s for s, side in enumerate(self.sides)
                     if side.switch_timer == 0 and side.bench() and side.mon.hp > 0)

    # Pieces of a turn, public so a planner can evaluate one decision mid-turn ---------------

    def land_charged(self, s: int, move: Move, controllers: list[Controller], shield: bool | None = None) -> bool:
        """Throws `move` for side s. `shield` forces the defender's choice instead of asking it."""
        t = self.turn
        side, foe = self.sides[s], self.sides[1 - s]
        mon, target = side.mon, foe.mon
        if mon.hp <= 0 or target.hp <= 0 or mon.energy < move.energy:
            return False
        # Fast moves still going (started this turn, or registering this turn, too) land right
        # after this charged move, unless it knocks their user out.
        floating = [x for x in (0, 1) if self.sides[x].fast_due >= t]
        if mon.species.ability == "stance_change" and mon.form != "blade":
            mon.set_form("blade")   # before the hit, which lands with Blade form's Attack
        # The hardest hit it could have thrown with the energy it had: what a defender weighs, not
        # knowing which move is coming (anyone counting energy knows that much).
        worst = max(damage(c, mon.species, target.species, mon.atk_stage, target.def_stage)
                    for c in mon.charged if c.energy <= mon.energy)
        mon.energy -= move.energy
        self.last_charged = t
        full = damage(move, mon.species, target.species, mon.atk_stage, target.def_stage)
        shields_before, hp_before = foe.shields, target.hp
        if foe.shields > 0:
            if shield is None:
                shield = bool(controllers[1 - s].shield(View(self, 1 - s), move))
        else:
            shield = False
        if shield:
            foe.shields -= 1
            if target.species.ability == "stance_change" and target.form == "blade":
                target.set_form("")
        target_form = target.form
        disguise = not shield and target_form == "disguised"
        dealt = 1 if shield or disguise else full
        target.hp = max(0, target.hp - dealt)
        target.after_hit()
        if move.buff_chance and self.rng.random() < move.buff_chance:
            mon.atk_stage = _clamp(mon.atk_stage + move.buff_self[0])
            mon.def_stage = _clamp(mon.def_stage + move.buff_self[1])
            target.atk_stage = _clamp(target.atk_stage + move.buff_opponent[0])
            target.def_stage = _clamp(target.def_stage + move.buff_opponent[1])
        if disguise:
            target.set_form("busted")
        shown = mon.base_move(move)
        if mon.species.ability == "gulp_missile" and move.id in GULP_TRIGGERS:
            mon.set_form("gulping" if mon.hp > mon.max_hp / 2 else "gorging")
        elif mon.species.ability == "hunger_switch":
            mon.set_form("" if mon.form == "hangry" else "hangry")
        self.seen[s][mon.species.id]["charged"].add(shown.id)
        mon.thrown += 1
        target.taken += 1
        side.last_shielded = shield
        if shields_before > 0:
            foe.shielded_last = shield
        self._event(s, "charged", mon.species.id, shown, {
            "shielded": shield, "damage": dealt, "full_damage": full, "worst_damage": worst, "disguise": disguise,
            "target": target.species.id, "target_hp": hp_before, "target_shields": shields_before,
            "target_form": target_form, "attacker_hp": mon.hp, "type": move.type})
        if not shield and target_form in GULP_MISSILE:
            self._gulp(1 - s)
        for x in floating:
            if self.sides[x].mon.hp > 0:
                self._land_fast(x)
        for x in self.sides:   # every cooldown resets: both act again next turn
            x.busy_until = t + 1
            x.fast_due = -1
            x.switch_timer = max(0, x.switch_timer - CHARGED_SWITCH_TURNS)
        return True

    def handle_faints(self, controllers: list[Controller]) -> None:
        fainted = [s for s in (0, 1) if self.sides[s].mon.hp <= 0]
        if not fainted:
            return
        for s in fainted:
            self._event(s, "faint", self.sides[s].mon.species.id)
        left = [self.sides[s].remaining() for s in (0, 1)]
        if 0 in left:
            self.done = True
            self.winner = -1 if left == [0, 0] else (0 if left[1] == 0 else 1)
            return
        for side in self.sides:
            side.fast_due = -1
            side.busy_until = self.turn + 1
        # After a double knockout, both pick before either replacement comes in.
        picks = [(s, controllers[s].replace(View(self, s))) for s in fainted]
        for s, pick in picks:
            bench = self.sides[s].bench()
            self._switch_in(s, pick if pick in bench else bench[0], timer=False)
        self.replaced += tuple(fainted)

    def end_turn(self, charged_used: bool) -> None:
        if not charged_used:
            self.clock += 1
        for side in self.sides:
            if side.switch_timer > 0:
                side.switch_timer -= 1
        self.turn += 1
        if not self.done and self.clock >= TIME_LIMIT_TURNS:
            self.done = True
            score = [(side.remaining(), sum(m.hp / m.max_hp for m in side.mons)) for side in self.sides]
            self.winner = -1 if score[0] == score[1] else (0 if score[0] > score[1] else 1)
        # After a charged move, shielded or not, the game pauses: a free switch for either side.
        # Not after a faint: the next turn starts with the replacement in.
        self.pause = (self._pause_sides() if charged_used and self.FREE_SWITCH and not self.done and not self.replaced
                      else ())
        self.replaced = ()

    def finish_replace(self, s: int, i: int, controllers: list[Controller]) -> None:
        """The rest of a turn from side s's pick after a faint: bench slot i comes in, the other
        side picks too after a double knockout, and the turn ends (no pause after a faint)."""
        self._switch_in(s, i, timer=False)
        self.replaced += (s,)
        self.handle_faints(controllers)
        if not self.done:
            self.end_turn(self.last_charged == self.turn)

    def switch_in(self, s: int, i: int, timer: bool) -> None:
        self._switch_in(s, i, timer)

    # Internals ------------------------------------------------------------------------------

    def wins_cmp(self, s: int) -> bool:
        """Whether side s's charged move goes first when both throw on the same turn (CMP: the
        higher Attack stat, before any shadow bonus or buffs). Equal attack is a coin flip, which
        nobody can count on."""
        return self._attack_stat(s) > self._attack_stat(1 - s)

    def _attack_stat(self, s: int) -> float:
        """What CMP goes by: the Attack stat as it is, without the shadow bonus or buffs."""
        return self.sides[s].mon.species.cmp_atk

    def _land_fast(self, s: int) -> None:
        side, foe = self.sides[s], self.sides[1 - s]
        started = side.busy_until - side.mon.fast.turns
        side.fast_due = -1
        mon, target = side.mon, foe.mon
        if target.hp <= 0:
            return
        dmg = damage(mon.fast, mon.species, target.species, mon.atk_stage, target.def_stage)
        target.hp = max(0, target.hp - dmg)
        target.after_hit()
        mon.energy = min(MAX_ENERGY, mon.energy + mon.fast.energy_gain)
        self.seen[s][mon.species.id]["fast"] = mon.base_move(mon.fast)
        self._event(s, "fast", mon.species.id, mon.fast, {
            "damage": dmg, "target": target.species.id, "target_hp": target.hp + dmg,
            "target_shields": foe.shields, "started": started})

    def _gulp(self, s: int) -> None:
        """Side s's Cramorant took a charged move holding its catch, and spits it back."""
        mon, target = self.sides[s].mon, self.sides[1 - s].mon
        catch = mon.form
        atk, df = GULP_MISSILE[catch]
        dmg = math.floor(GULP_POWER * target.max_hp) + 1
        hp_before = target.hp
        target.hp = max(0, target.hp - dmg)
        target.after_hit()
        target.atk_stage = _clamp(target.atk_stage + atk)
        target.def_stage = _clamp(target.def_stage + df)
        mon.set_form("")
        self._event(s, "gulp", mon.species.id, None, {
            "catch": catch, "damage": dmg, "target": target.species.id, "target_hp": hp_before})

    def _switch_in(self, s: int, i: int, timer: bool, free: bool = False) -> None:
        """`free`: a switch in the pause after a charged move, so the Pokémon coming in plays this
        turn (the one about to start)."""
        side = self.sides[s]
        out = side.mon
        out.leave()
        side.active = i
        side.entered = self.turn
        side.busy_until = self.turn if free else self.turn + 1
        side.fast_due = -1
        if timer:
            side.switch_timer = SWITCH_TURNS
        self._reveal(s, side.mon.species.id)
        self._event(s, "enter", side.mon.species.id, info={"switch": timer, **({"free": True} if free else {})})

    def _reveal(self, s: int, species_id: str) -> None:
        self.seen[s].setdefault(species_id, {"fast": None, "charged": set()})

    def _event(self, s: int, kind: str, species: str, move: Move | None = None, info: dict | None = None) -> None:
        if self.log is not None:
            self.log.append(Event(self.turn, s, kind, species, move, info or {}))


def _clamp(stage: int) -> int:
    return max(-MAX_STAGE, min(MAX_STAGE, stage))


class View:
    """What one player sees. The opponent's energy, bench and unseen moves aren't here."""
    __slots__ = ("_b", "side")

    def __init__(self, battle: Battle, side: int):
        self._b = battle
        self.side = side

    # Yours, in full.
    @property
    def me(self) -> Side:
        return self._b.sides[self.side]

    @property
    def mon(self) -> Mon:
        return self._b.sides[self.side].mon

    @property
    def can_switch(self) -> bool:
        me = self.me
        return me.switch_timer == 0 and bool(me.bench())

    @property
    def pause(self) -> bool:
        """In the pause after a charged move, where this side can switch for free: its choices are a
        bench Pokémon or WAIT (stay). The other side chooses at the same time."""
        return self.side in self._b.pause

    def legal_actions(self) -> list[tuple[str, int]]:
        me = self.me
        if self.pause:
            return [SWITCH(i) for i in me.bench()] + [WAIT]
        acts = [FAST] + [CHARGED(i) for i, c in enumerate(me.mon.charged) if me.mon.energy >= c.energy]
        if me.switch_timer == 0:
            acts += [SWITCH(i) for i in me.bench()]
        return acts + [WAIT] if self._b.WAITING else acts

    # The battle, as the screen shows it.
    @property
    def turn(self) -> int:
        return self._b.turn

    @property
    def clock(self) -> int:
        return self._b.clock

    @property
    def foe_species(self) -> Species:
        return self._b.sides[1 - self.side].mon.species

    @property
    def foe_hp(self) -> int:
        return self._b.sides[1 - self.side].mon.hp

    @property
    def foe_stages(self) -> tuple[int, int]:
        m = self._b.sides[1 - self.side].mon
        return m.atk_stage, m.def_stage

    @property
    def foe_shields(self) -> int:
        return self._b.sides[1 - self.side].shields

    @property
    def foe_remaining(self) -> int:
        return self._b.sides[1 - self.side].remaining()

    @property
    def last_charged(self) -> int:
        """The turn the last charged move landed (either side's)."""
        return self._b.last_charged

    @property
    def foe_entered(self) -> int:
        return self._b.sides[1 - self.side].entered

    @property
    def queued_after(self) -> int | None:
        """In a CMP tie they won (you both threw this turn and theirs goes first): the index of your
        own charged move, which lands right after theirs if your Pokémon survives it. Else None."""
        tie = self._b.tie
        if not tie or tie["order"][0][0] == self.side:
            return None
        mon = self.mon
        mine = next(m for s, m in tie["order"] if s == self.side)
        return next((i for i, c in enumerate(mon.charged) if mon.base_move(c).id == mine), None)

    @property
    def foe_timer(self) -> tuple[int, int]:
        """(turns until they can act, turns until their fast move lands or −1), as of the start of this
        turn: you see their fast move animation start, but not a choice they make this same turn."""
        foe, t = self._b.sides[1 - self.side], self._b.turn
        if foe.busy_until == t + foe.mon.fast.turns and foe.fast_due == foe.busy_until - 1:
            return 0, -1   # started this turn
        return max(0, foe.busy_until - t), (foe.fast_due - t if foe.fast_due >= t else -1)

    def foe_seen(self) -> dict[str, dict]:
        """Species id -> {"fast": Move or None, "charged": set of move ids} for every opponent seen."""
        return self._b.seen[1 - self.side]

    def foe_in_form(self, move: Move) -> Move:
        """`move` (as listed, the way you saw it) as the Pokémon they have in would use it now:
        Morpeko's Aura Wheel is Dark while it's Hangry, and Aegislash's fast move is the real one
        in Blade form. The form shows on screen."""
        mon = self._b.sides[1 - self.side].mon
        return mon.alt.get(move.id, move) if mon.form in ("hangry", "blade") else move

    def foe_form_of(self, species_id: str) -> str:
        """An opponent Pokémon's form, which the screen shows like its HP."""
        for m in self._b.sides[1 - self.side].mons:
            if m.species.id == species_id:
                return m.form
        return ""

    def foe_hp_of(self, species_id: str) -> int | None:
        """HP of an opponent Pokémon you've seen (the game shows it when it's out; you remember it after)."""
        for m in self._b.sides[1 - self.side].mons:
            if m.species.id == species_id:
                return m.hp
        return None

    def seen_copy(self) -> list[dict[str, dict]]:
        return [{k: {"fast": v["fast"], "charged": set(v["charged"])} for k, v in d.items()} for d in self._b.seen]
