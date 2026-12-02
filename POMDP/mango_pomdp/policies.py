"""Opponent models and baseline players.

The proposal models the opponent's policy as a distribution over styles. Each style here is
a small stochastic policy over two decisions the belief can see the opponent make:

  throw:  with this much energy, against that target, fast move or which charged move?
  shield: a charged move is coming in; shield it? Decided blind, as a person does: not knowing
          which move it is, only what the thrower could have afforded (`blind_threat`).

Each style picks its preferred choice with probability 1 − ε and anything legal otherwise,
so `throw_probs` and `shield_prob` double as likelihoods for the belief update.

  shielder  shields everything while it has shields; throws its cheapest move as soon as it can
  baiter    baits with the cheap move while you have shields, then nukes; shields big hits only
  nuker     saves for its hardest-hitting move; shields only what would knock it out
  casual    throws whatever it has as soon as it can; shields half the time

Switching and replacements use a type-matchup estimate and aren't part of the likelihood.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass

from .battle import CHARGED, FAST, SWITCH, WAIT, Mon, View
from .gamedata import Move, Species, damage, load

STYLES = ("shielder", "baiter", "nuker", "casual")


@dataclass(slots=True)
class ThrowContext:
    species: Species
    charged: tuple[Move, ...]
    energy: int
    atk_stage: int
    target: Species
    target_hp: int
    target_def_stage: int
    target_shields: int
    hp: int | None = None         # the thrower's HP, and what the target's next fast move would take
    incoming: int | None = None   # off it (None when that move hasn't been seen)


@dataclass(slots=True)
class ShieldContext:
    hp: int
    max_hp: int
    full_damage: int   # of the hit weighed: shielding blind, the hardest one they could have thrown
    shields: int


def blind_threat(view: View, move: Move) -> Move:
    """What a shield decision weighs, not knowing which move is coming: the hardest hit the thrower
    could have thrown, among its charged moves it had the energy for just before this throw (the
    energy a counter knows; `move` only gives what it paid). It reads the battle the view is in, so
    it takes the thrower's moveset as known: in a rollout, the sampled one."""
    foe = view._b.sides[1 - view.side].mon
    had = foe.energy + move.energy
    mon = view.mon
    options = [c for c in foe.charged if c.energy <= had] or [move]
    return max(options, key=lambda c: damage(c, foe.species, mon.species, foe.atk_stage, mon.def_stage))


# Matchups ---------------------------------------------------------------------------------

def turns_to_ko(att: Species, fast: Move, charged: tuple[Move, ...], dfn: Species, hp: int) -> float:
    """Rough turns for `att` to take `hp` off `dfn`: fast move damage plus energy spent on its best move."""
    fdmg = damage(fast, att, dfn) / fast.turns
    ept = fast.energy_gain / fast.turns
    dpe = max((damage(c, att, dfn) / c.energy for c in charged if c.energy), default=0.0)
    return hp / max(fdmg + ept * dpe, 1e-6)


def likely_moves(species_id: str, seen: dict | None) -> tuple[Move, tuple[Move, ...]]:
    """An opponent's moves as a player would guess them: what's been seen, PvPoke's moveset for the rest."""
    gd = load()
    fast, charged = gd.recommended(species_id)
    if seen:
        fast = seen["fast"] or fast
        known = tuple(gd.moves[c] for c in seen["charged"])
        charged = (known + tuple(c for c in charged if c.id not in seen["charged"]))[:2]
    return fast, charged


def matchup(mon: Mon, hp: int, foe: Species, foe_hp: int, foe_seen: dict | None) -> float:
    """log(how long they take to KO you / how long you take to KO them). Positive is good for you."""
    ffast, fcharged = likely_moves(foe.id, foe_seen)
    # Both can be at 0 when both faint on the same turn and the replacements are being picked.
    mine = turns_to_ko(mon.species, mon.fast, mon.charged, foe, max(foe_hp, 1))
    theirs = turns_to_ko(foe, ffast, fcharged, mon.species, max(hp, 1))
    return math.log(theirs / mine)


# Styles -----------------------------------------------------------------------------------

# "mirror" is an opponent who plays as the planner's own default policy does (planner._theirs):
# the baiter's throws and shields, with good timing and catching. Its decisions read as the baiter's.
ALIAS = {"mirror": "baiter"}


def preferred_throw(style: str, ctx: ThrowContext) -> int | None:
    """Index of the charged move this style throws now, or None to keep fast moving."""
    style = ALIAS.get(style, style)
    affordable = [i for i, c in enumerate(ctx.charged) if ctx.energy >= c.energy]
    if not affordable:
        return None
    dmg = [damage(c, ctx.species, ctx.target, ctx.atk_stage, ctx.target_def_stage) for c in ctx.charged]

    def gain(c):   # a chance to raise its own stats or lower theirs counts for a move; lowering its own, against
        helps = all(x >= 0 for x in c.buff_self) and all(x <= 0 for x in c.buff_opponent)
        return c.buff_chance if helps else -c.buff_chance

    def hardest(options):
        """The hardest hit, counting no more than it takes to knock them out; between equal hits,
        the cheaper (Altaria's Sky Attack does what Flamethrower does to Hippowdon, for 5 less),
        then the one whose stat change helps (Moonblast's 10% Attack drop)."""
        return max(options, key=lambda i: (min(dmg[i], ctx.target_hp), -ctx.charged[i].energy, gain(ctx.charged[i])))

    cheapest = min(affordable, key=lambda i: (ctx.charged[i].energy, -dmg[i]))
    best = hardest(range(len(ctx.charged)))
    kills = [i for i in affordable if dmg[i] >= ctx.target_hp]
    if style == "shielder":
        return cheapest if ctx.target_shields else hardest(affordable)
    if style == "baiter":
        if ctx.hp is not None and ctx.incoming is not None and ctx.hp <= ctx.incoming:
            # Their next fast move knocks it out: there's no later throw to bait for. Hit hardest.
            return hardest(affordable)
        if ctx.target_shields:
            # What they'd shield (the baiter's own shield rule): a knockout or a big hit.
            worth = [d >= ctx.target_hp or d >= 0.4 * ctx.target.hp for d in dmg]
            if best in affordable:
                # A bait only works if the move it could be is worth a shield. If it isn't, there's
                # nothing to bait them into: hit hardest.
                return cheapest if worth[best] else best
            # They count your energy, so with the bigger move out of reach the cheap one has to be a
            # threat on its own. Otherwise keep fast moving toward the bigger one.
            return cheapest if best == cheapest or worth[cheapest] else None
        if kills:
            return min(kills, key=lambda i: ctx.charged[i].energy)
        return best if best in affordable else None
    if style == "nuker":
        if kills and not ctx.target_shields:
            return min(kills, key=lambda i: ctx.charged[i].energy)
        return best if best in affordable else None
    if style == "casual":
        return affordable[0]
    raise ValueError(style)


def _effects_as_good(b: Move, a: Move) -> bool:
    """Whether move b's chance to change stats is at least as good for its thrower as move a's:
    the same, or a has none and b's only helps (raises its own stats or lowers theirs, like
    Moonblast's 10% Attack drop). A move that lowers its own stats is never compared."""
    if (b.buff_chance, b.buff_self, b.buff_opponent) == (a.buff_chance, a.buff_self, a.buff_opponent):
        return True
    helps = all(x >= 0 for x in b.buff_self) and all(x <= 0 for x in b.buff_opponent)
    return not a.buff_chance and helps


def undominated(view: View, acts: list) -> list:
    """`acts` less any charged move another one there does as well for no more energy: as much
    damage to the Pokémon in now (counting no more than knocks it out), with a stat change at
    least as good (_effects_as_good). Against Hippowdon, Altaria's Flamethrower (55) loses to Sky
    Attack and to Moonblast (both 50, the same 52 damage, and Moonblast may lower its Attack). A
    Pokémon with a form ability (Cramorant's Dive catches a Gulp Missile) keeps all its moves."""
    mon = view.mon
    charged = [a[1] for a in acts if a[0] == "charged"]
    if len(charged) < 2 or mon.species.ability:
        return acts
    moves = {i: mon.charged[i] for i in charged}
    hit = {i: min(damage(m, mon.species, view.foe_species, mon.atk_stage, view.foe_stages[1]), view.foe_hp)
           for i, m in moves.items()}
    beaten = {i for i in charged for j in charged
              if j != i and hit[j] >= hit[i] and moves[j].energy <= moves[i].energy
              and _effects_as_good(moves[j], moves[i])
              and (hit[j] > hit[i] or moves[j].energy < moves[i].energy or not _effects_as_good(moves[i], moves[j])
                   or j < i)}
    return [a for a in acts if not (a[0] == "charged" and a[1] in beaten)]


def throw_probs(style: str, ctx: ThrowContext, eps: float) -> dict[int | None, float]:
    style = ALIAS.get(style, style)
    options: list[int | None] = [None] + [i for i, c in enumerate(ctx.charged) if ctx.energy >= c.energy]
    if style in ("learned", "none"):   # the learned model (opponent_model.Learned), or no model of play at all:
        return {o: 1 / len(options) for o in options}   # the belief learns nothing about style from it
    if style == "casual" and len(options) > 1:
        # Throws something as soon as it can, any of them.
        probs = {o: eps / len(options) for o in options}
        for o in options[1:]:
            probs[o] += (1 - eps) / (len(options) - 1)
        return probs
    pref = preferred_throw(style, ctx)
    probs = {o: eps / len(options) for o in options}
    probs[pref] += 1 - eps
    return probs


def shield_prob(style: str, ctx: ShieldContext, eps: float) -> float:
    style = ALIAS.get(style, style)
    if ctx.shields <= 0:
        return 0.0
    if style in ("learned", "none"):   # uninformative about style, as in throw_probs
        return 0.5
    lethal = ctx.full_damage >= ctx.hp
    if style == "shielder":
        want = True
    elif style == "baiter":
        want = lethal or ctx.full_damage >= 0.4 * ctx.max_hp
    elif style == "nuker":
        want = lethal
    elif style == "casual":
        return 0.5
    else:
        raise ValueError(style)
    return 1 - eps if want else eps


SWITCH_THRESHOLD = {"shielder": -0.6, "baiter": -0.5, "nuker": -0.8, "casual": None}


class Heuristic:
    """A player that follows one style. Plays from a View only, so it never sees your energy."""

    def __init__(self, style: str, eps: float = 0.1, seed: int | None = None, switches: bool = True):
        self.style = ALIAS.get(style, style)
        self.eps = eps
        self.rng = random.Random(seed)
        self.switches = switches
        self.name = style

    def throw_context(self, view: View) -> ThrowContext:
        mon = view.mon
        fast = view.foe_seen().get(view.foe_species.id, {}).get("fast")   # their fast move, once seen
        incoming = damage(fast, view.foe_species, mon.species, view.foe_stages[0], mon.def_stage) if fast else None
        return ThrowContext(mon.species, mon.charged, mon.energy, mon.atk_stage,
                            view.foe_species, view.foe_hp, view.foe_stages[1], view.foe_shields, mon.hp, incoming)

    def act(self, view: View) -> tuple[str, int]:
        if self.switches and view.can_switch:
            sw = self.switch_choice(view)
            if sw is not None:
                return SWITCH(sw)
        if view.pause:
            return WAIT   # the free switch after a charged move: stays in
        probs = throw_probs(self.style, self.throw_context(view), self.eps)
        choice = self.rng.choices(list(probs), list(probs.values()))[0]
        return FAST if choice is None else CHARGED(choice)

    def switch_choice(self, view: View) -> int | None:
        threshold = SWITCH_THRESHOLD[self.style]
        # Only reconsider when a new matchup starts, the way a player would.
        if threshold is None or max(view.me.entered, view.foe_entered) < view.turn - 2:
            return None
        seen = view.foe_seen().get(view.foe_species.id)
        now = matchup(view.mon, view.mon.hp, view.foe_species, view.foe_hp, seen)
        if now >= threshold:
            return None
        scored = [(matchup(view.me.mons[i], view.me.mons[i].hp, view.foe_species, view.foe_hp, seen), i)
                  for i in view.me.bench()]
        best, i = max(scored)
        return i if best > now + 0.5 else None

    def shield(self, view: View, move: Move) -> bool:
        mon = view.mon
        if mon.form == "disguised":
            return False   # Mimikyu's Disguise takes this one for free
        full = damage(blind_threat(view, move), view.foe_species, mon.species, view.foe_stages[0], mon.def_stage)
        p = shield_prob(self.style, ShieldContext(mon.hp, mon.max_hp, full, view.me.shields), self.eps)
        return self.rng.random() < p

    def replace(self, view: View) -> int:
        seen = view.foe_seen().get(view.foe_species.id)
        return max(view.me.bench(),
                   key=lambda i: matchup(view.me.mons[i], view.me.mons[i].hp, view.foe_species, view.foe_hp, seen))


class Timed:
    """Wraps a policy to throw on "good timing", a heuristic (sometimes throwing at once is better,
    and the planner weighs both). Their fast move in progress still lands, right after a charged
    move, and cooldowns reset, which hands them the turns they had left. So when the base policy
    would throw while their fast move is still going, this fast moves instead if its own fast move
    ends by the time theirs lands, or else waits, and throws on the turn theirs lands."""

    def __init__(self, base):
        self.base = base
        self.name = getattr(base, "name", "timed")

    def act(self, view: View) -> tuple[str, int]:
        a = self.base.act(view)
        if a[0] != "charged":
            return a
        _, lands = view.foe_timer
        if lands <= 0:   # they're free, or their fast move lands this turn
            return a
        return FAST if view.mon.fast.turns <= lands else WAIT

    def shield(self, view: View, move: Move) -> bool:
        return self.base.shield(view, move)

    def replace(self, view: View) -> int:
        return self.base.replace(view)


class RandomPlayer:
    name = "random"

    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)

    def act(self, view: View) -> tuple[str, int]:
        if view.pause:   # the free switch after a charged move: switch or stay, at random
            return self.rng.choice(view.legal_actions())
        return self.rng.choice([a for a in view.legal_actions() if a != WAIT])   # never idles, like the styles

    def shield(self, view: View, move: Move) -> bool:
        return self.rng.random() < 0.5

    def replace(self, view: View) -> int:
        return self.rng.choice(view.me.bench())
