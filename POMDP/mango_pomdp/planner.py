"""Online POMDP planning: belief-sampled Monte Carlo rollouts.

At each decision that matters (a charged move is affordable, a switch makes sense, a shield,
a replacement), for each candidate action a and k = 1..K:

    sample a hypothesis h_k ~ b                     (back line, movesets, style)
    s_k = determinize(b, h_k)                       (your real state + h_k, counted energy)
    G_k(a) = reward of playing a, then the rollout policy for you and h_k's style for them

Every action is scored on the same K hypotheses and random seeds (common random numbers),
so the comparison is between actions, not between luck. The planner starts from what the
rollout policy itself would do and moves off it only when the paired differences say another
action is better by more than `z` standard errors. Taking the plain argmax of a dozen noisy
win/loss samples turned out to throw away good defaults often enough to lose to the rollout
policy; with the test, one-step lookahead keeps its policy-improvement property in practice.

A rollout scores +1 / 0 / −1 for the result plus `margin_weight` × the HP difference left
(as a fraction of each team's total), which separates close wins from blowouts.

The actions, on every turn your Pokémon is free: a fast move (which locks it in for the move's
length), a charged move it has the energy for, a switch to either bench Pokémon (when the switch
timer allows), or waiting. When they throw: shield or not, while you have shields. After a
faint: which Pokémon comes in. In the pause after every charged move (Battle): switch for free,
or stay. A shield is decided blind, as you decide it: not knowing which move is coming, each
rollout draws it from the moves that version of them could afford and would throw. `switch_at` decides which of those the planner weighs with
rollouts on a given free turn (the rest of the time it fast moves):
  "start"      fast and charged moves whenever a charged move is affordable; switches within 2
               turns of a new matchup
  "zero-turn"  that, and switches in the pause after any charged move (thrown, shielded or
               taken): a 0-turn switch, which costs no turn
  "catch"      that, and catching. Whenever their counted energy is within one fast move of a
               charged move, it also weighs switching now, and for each bench Pokémon "wait,
               then switch to it the turn they throw", so the throw lands on the new Pokémon.
               Waiting keeps it free to switch that turn instead of being locked into a fast
               move. Choices are simultaneous, so the throw turn is a prediction: in each
               rollout `turns_to_throw` gets it from the counted energy and the sampled style.
  "any"        every legal action on every free turn (the default): fast, each affordable
               charged move, each switch the timer allows, and waiting, plus the catch plans
               above when they're near a throw

With "catch" or "any", our side's rollout policy catches too (`_Catcher`, unless
`rollout_catch=False`): the baiter heuristic, except that when the opponent is about to throw a
big hit that a bench Pokémon takes much less of, it stays free and switches on the throw turn.
So a rollout values a catch the planner would make later, not only one it starts now.

This is the "lookahead with rollouts" online method for POMDPs (Kochenderfer et al.,
Algorithms for Decision Making, ch. 22), with the opponent's play folded into the transition
model through the belief over styles. Swapping `Belief` for `Oracle` gives the same planner
with perfect information, which bounds what better inference could buy.
"""
from __future__ import annotations

import dataclasses
import random
import time

from .battle import FAST, SWITCH, WAIT, Battle, View
from .belief import Belief, Oracle
from .gamedata import MAX_ENERGY, GameData, Move, damage
from .policies import (STYLES, Heuristic, ShieldContext, ThrowContext, Timed, preferred_throw, shield_prob,
                       undominated)
from .team_prior import TeamPrior, TeamSpec

SWITCH_AT = ("start", "zero-turn", "catch", "any")
FARM = ("farm", 0)   # a candidate: farm their Pokémon down with fast moves (_Farm)


def _learned_throw(b: Battle, s: int, energy: int) -> Move | None:
    """The learned opponent's most likely choice at this energy: a charged move, or None to hold."""
    from .opponent_model import allowed_throws, cheap_big, default_model
    mon, model = b.sides[s].mon, default_model()
    if model is None or cheap_big(mon) is None:
        return None
    saved, mon.energy = mon.energy, energy
    try:
        if not allowed_throws(mon)[1]:
            return None
        p = model.p_throw(b, s)
    finally:
        mon.energy = saved
    choice = max(range(3), key=lambda k: p[k])
    return None if choice == 0 else mon.charged[cheap_big(mon)[choice - 1]]


def next_throw(b: Battle, s: int, style: str) -> tuple[int, Move] | None:
    """(turns until side s throws a charged move, which move), if it plays `style` and throws
    within its next fast move; None if it won't be ready that soon. Reads s's real energy, so in a
    rollout (a determinized belief state) that is the counted energy."""
    side, other = b.sides[s], b.sides[1 - s]
    mon, target, t = side.mon, other.mon, b.turn

    def throw(energy: int) -> Move | None:
        if style == "learned":
            return _learned_throw(b, s, min(energy, MAX_ENERGY))
        ctx = ThrowContext(mon.species, mon.charged, min(energy, MAX_ENERGY), mon.atk_stage,
                           target.species, target.hp, target.def_stage, other.shields, mon.hp,
                           damage(target.fast, target.species, mon.species, target.atk_stage, mon.def_stage))
        i = preferred_throw(style, ctx)
        return None if i is None else mon.charged[i]

    if side.busy_until <= t:   # free now: throws now, or fast moves once more first
        now = throw(mon.energy)
        if now:
            return 0, now
        later = throw(mon.energy + mon.fast.energy_gain)
        return (mon.fast.turns, later) if later else None
    gain = mon.fast.energy_gain if side.fast_due >= t else 0
    later = throw(mon.energy + gain)
    return (side.busy_until - t, later) if later else None


def turns_to_throw(b: Battle, s: int, style: str) -> int | None:
    nxt = next_throw(b, s, style)
    return None if nxt is None else nxt[0]


class _Farmer:
    """Farms down: keeps fast moving instead of throwing at a Pokémon with no shields left, when its
    fast moves knock that Pokémon out before it can afford a charged move. Throwing then only wastes
    energy the next matchup could use. Not against their last Pokémon, where the energy is no use.
    Reads the battle it's in (the counted energy, in a rollout), like _Catcher."""

    def __init__(self, base, battle: Battle, side: int):
        self.base, self.b, self.side = base, battle, side

    def farms(self) -> bool:
        b, s = self.b, self.side
        mine, theirs = b.sides[s], b.sides[1 - s]
        me, foe = mine.mon, theirs.mon
        if theirs.shields or theirs.remaining() <= 1 or not foe.charged:
            return False
        hit = damage(me.fast, me.species, foe.species, me.atk_stage, foe.def_stage)
        mine_turns = -(-foe.hp // max(hit, 1)) * me.fast.turns   # until my last fast move lands, plus one
        need = min(c.energy for c in foe.charged) - foe.energy
        free = max(0, theirs.busy_until - b.turn)
        theirs_turns = free if need <= 0 else free + -(-need // max(foe.fast.energy_gain, 1)) * foe.fast.turns
        return mine_turns <= theirs_turns

    def act(self, view):
        a = self.base.act(view)
        return FAST if a[0] == "charged" and self.farms() else a

    def shield(self, view, move):
        return self.base.shield(view, move)

    def replace(self, view):
        return self.base.replace(view)


def take_throw(b: Battle, side: int, move: Move, shield: bool, ctrls, mine: int | None = None) -> None:
    """The rest of a turn from a shield decision: their `move` lands on `side`, shielded or not; then,
    in a CMP tie they won, side's own charged move (`mine`, an index) right after, if both Pokémon are
    still up (so shielding a hit that would knock you out also saves your knockout); then faints and
    the end of the turn."""
    foe = 1 - side
    b.land_charged(foe, move, ctrls, shield=shield)
    if mine is not None and b.sides[side].mon.hp > 0 and b.sides[foe].mon.hp > 0:
        b.land_charged(side, b.sides[side].mon.charged[mine], ctrls)
    b.handle_faints(ctrls)
    b.end_turn(True)


def first_throw(b: Battle, s: int) -> int | None:
    """The first turn side s could start a charged move: free, with the energy for its cheapest one.
    Reads s's real energy, so in a rollout that's the counted energy. None with no charged moves."""
    side, t = b.sides[s], b.turn
    mon = side.mon
    if not mon.charged:
        return None
    need = min(c.energy for c in mon.charged)
    free = max(side.busy_until, t)
    energy = mon.energy + (mon.fast.energy_gain if side.fast_due >= t else 0)   # the fast move in progress
    if energy >= need:
        return free
    return free + -(-(need - energy) // max(mon.fast.energy_gain, 1)) * mon.fast.turns


class _Holder:
    """Holds a knockout for extra farm, as strong players do. When the charged move it's about to
    throw would knock out their Pokémon for sure (no shields left, not their last Pokémon), it fast
    moves instead, as long as it's free to throw again by the first turn they could throw; on that
    very turn only if it wins CMP, since when both throw at once the higher attack goes first and a
    knocked-out Pokémon's move is canceled. The extra fast moves bank energy for its next matchup,
    and the energy their Pokémon builds meanwhile goes down with it. It throws at once instead when
    their fast moves landing first would knock it out, or when its energy is full; `careful`, also
    when they could switch out before the throw. (In your arena games you held 59 knockouts, 20 of
    them while the bot could have switched out; it never did.) Reads the battle it's in (the
    counted energy, in a rollout). `slack`: how many more fast moves of its own the hold must
    survive, still throwing first, beyond the one it makes now: for a throw that can go late (on
    the phone, a fast tap already sent goes before the charged one)."""

    def __init__(self, base, battle: Battle, side: int, careful: bool = False, slack: int = 0):
        self.base, self.b, self.side, self.careful, self.slack = base, battle, side, careful, slack

    def holds(self, move: Move) -> bool:
        b, s, t = self.b, self.side, self.b.turn
        mine, theirs = b.sides[s], b.sides[1 - s]
        me, foe = mine.mon, theirs.mon
        if theirs.shields or theirs.remaining() <= 1 or me.energy >= MAX_ENERGY or foe.form == "disguised":
            return False
        if damage(move, me.species, foe.species, me.atk_stage, foe.def_stage) < foe.hp:
            return False   # not a knockout
        ready = t + me.fast.turns * (1 + self.slack)   # when it's free to throw again, after one more fast move
        first = first_throw(b, 1 - s)
        if first is not None and (ready > first or (ready == first and not b.wins_cmp(s))):
            return False
        if self.careful and theirs.switch_timer <= ready - t:
            return False   # they could switch it out (or catch the throw) before then
        # Their fast moves that land before the throw (one landing on that turn comes after it).
        land = theirs.fast_due if theirs.fast_due >= t else max(theirs.busy_until, t) + foe.fast.turns - 1
        hits = 0 if land >= ready else 1 + (ready - 1 - land) // foe.fast.turns
        return me.hp > hits * damage(foe.fast, foe.species, me.species, foe.atk_stage, me.def_stage)

    def act(self, view):
        a = self.base.act(view)
        return FAST if a[0] == "charged" and self.holds(view.mon.charged[a[1]]) else a

    def shield(self, view, move):
        return self.base.shield(view, move)

    def replace(self, view):
        return self.base.replace(view)


def sure_hold(battles: list[Battle], side: int, careful: bool = False, slack: int = 0) -> bool:
    """Whether to hold a knockout for extra farm (_Holder) in every one of these versions of the
    battle (the likely ones, from a belief): the cheapest affordable move that knocks them out is
    held in each, `slack` fast moves to spare."""
    for b in battles:
        me, foe = b.sides[side].mon, b.sides[1 - side].mon
        ko = [c for c in me.charged if me.energy >= c.energy
              and damage(c, me.species, foe.species, me.atk_stage, foe.def_stage) >= foe.hp]
        if not ko or not _Holder(None, b, side, careful, slack).holds(min(ko, key=lambda c: c.energy)):
            return False
    return bool(battles)


class _Noisy:
    """A policy that, `eps` of the time, chooses at random instead: any fast or charged move it can
    afford in place of what it would have done (so a switch it planned, a catch say, doesn't happen),
    and the other answer on a shield. For an opponent model that isn't sure of their exact reply."""

    def __init__(self, base, eps: float, seed: int):
        self.base, self.eps, self.rng = base, eps, random.Random(seed)
        self.name = getattr(base, "name", "noisy")

    def act(self, view):
        a = self.base.act(view)
        if self.rng.random() < self.eps:
            if view.pause:
                return WAIT   # a slip never switches
            return self.rng.choice([x for x in view.legal_actions() if x[0] in ("fast", "charged")])
        return a

    def shield(self, view, move):
        s = self.base.shield(view, move)
        if view.mon.form == "disguised":
            return s   # nobody shields into Mimikyu's Disguise
        return (not s) if self.rng.random() < self.eps else s

    def replace(self, view):
        return self.base.replace(view)


class _Catcher:
    """Our rollout policy: the baiter heuristic, plus catching. When the opponent (playing the
    sampled style, with the counted energy) is about to throw a move that would take at least
    `big` of our Pokémon's HP, and a bench Pokémon would take at most `ratio` of that damage,
    it stays free (fast moving only if that ends in time, else waiting) and switches to that
    Pokémon the turn they throw."""

    def __init__(self, base, battle: Battle, side: int, style: str, ratio: float = 0.6, big: float = 0.25):
        self.base, self.b, self.side, self.style, self.ratio, self.big = base, battle, side, style, ratio, big

    def target(self, view) -> tuple[int, int] | None:
        """(bench slot to catch with, turns until the throw), or None."""
        if not view.can_switch:
            return None
        nxt = next_throw(self.b, 1 - self.side, self.style)
        if nxt is None:
            return None
        when, move = nxt
        foe = self.b.sides[1 - self.side].mon
        mine = view.mon
        hit = damage(move, foe.species, mine.species, foe.atk_stage, mine.def_stage)
        if hit < self.big * mine.hp:
            return None
        bench = view.me.bench()
        taken = {i: damage(move, foe.species, view.me.mons[i].species, foe.atk_stage, view.me.mons[i].native[1])
                 for i in bench}
        slot = min(bench, key=lambda i: (taken[i], -view.me.mons[i].hp))
        return (slot, when) if taken[slot] <= self.ratio * hit else None

    def act(self, view):
        if view.pause:   # a switch in the pause catches nothing: they see it before they throw
            return self.base.act(view)
        plan = self.target(view)
        if plan is None:
            return self.base.act(view)
        slot, when = plan
        if when == 0:
            return SWITCH(slot)
        if view.mon.fast.turns > when:
            return WAIT
        a = self.base.act(view)
        return FAST if a[0] == "switch" else a

    def shield(self, view, move):
        return self.base.shield(view, move)

    def replace(self, view):
        return self.base.replace(view)


class _Catch:
    """Rollout policy for "stay free, then switch to `slot` the turn they throw". It fast moves
    (or throws) while that leaves it free again in time, waits when a fast move would still be
    going on the turn they throw, and switches on that turn. Then it hands over to `then`."""

    def __init__(self, slot: int, then, battle: Battle, side: int, style: str, patience: int = 12):
        self.slot, self.then, self.b, self.side, self.style = slot, then, battle, side, style
        self.until = battle.turn + patience

    def act(self, view):
        if self.slot is None or not view.can_switch or self.slot not in view.me.bench() or view.turn > self.until:
            self.slot = None
            return self.then.act(view)
        if view.pause:
            return WAIT   # stay in, and keep waiting for the throw
        when = turns_to_throw(self.b, 1 - self.side, self.style)
        if when == 0:
            slot, self.slot = self.slot, None
            return SWITCH(slot)
        if when is not None and view.mon.fast.turns > when:
            return WAIT
        a = self.then.act(view)
        return FAST if a[0] == "switch" else a

    def shield(self, view, move):
        return self.then.shield(view, move)

    def replace(self, view):
        return self.then.replace(view)


class _Farm:
    """Rollout policy for "farm down": fast moves only, no charged moves and no switches, until the
    opponent's Pokémon in now faints or leaves, banking the energy for the next matchup. Then it
    hands over to `then`. A win condition the default rollout policy never plays, since it throws
    whenever it can."""

    def __init__(self, then, battle: Battle, side: int):
        self.then, self.b, self.side = then, battle, side
        self.target = battle.sides[1 - side].mon

    def act(self, view):
        if self.target is not None and self.target.hp > 0 and self.b.sides[1 - self.side].mon is self.target:
            return FAST
        self.target = None
        return self.then.act(view)

    def shield(self, view, move):
        return self.then.shield(view, move)

    def replace(self, view):
        return self.then.replace(view)


class _First:
    """Plays a fixed first action, then hands over."""

    def __init__(self, action, then):
        self.action, self.then = action, then

    def act(self, view):
        if self.action is not None:
            a, self.action = self.action, None
            return a
        return self.then.act(view)

    def shield(self, view, move):
        return self.then.shield(view, move)

    def replace(self, view):
        return self.then.replace(view)


class _Endgame:
    """One Pokémon left on each side: play the exact 1v1 solution (duel.py). It assumes nothing about
    how they play, only that they play their best, and can't be exploited. Their moves are the ones
    you've seen, then the belief's most likely moveset. Not used for Pokémon whose form changes
    mid-battle (Mimikyu, Cramorant, Morpeko), which the solver doesn't model."""

    def __init__(self, gd: GameData, seed: int | None):
        self.gd, self.rng = gd, random.Random(seed)
        self.players: dict = {}   # one solved duel, and the player for it, per pair of movesets

    def player(self, view: View, belief: Belief, incoming: Move | None = None):
        from .duel import DuelPlayer, Fighter, make_duel
        if view.me.remaining() != 1 or view.foe_remaining != 1:
            return None
        me, sp = view.mon, view.foe_species
        if me.species.ability or sp.ability:
            return None
        fast, charged = self._their_moves(sp.id, belief, incoming)
        if fast is None or not charged:
            return None
        gd = self.gd
        mine = Fighter(me.species, me.fast, tuple(me.charged))
        theirs = Fighter(sp, gd.moves[fast], tuple(gd.moves[c] for c in charged))
        pair = (mine, theirs) if view.side == 0 else (theirs, mine)
        key = tuple((f.species.id, f.fast.id, tuple(c.id for c in f.charged)) for f in pair)
        if key not in self.players:
            dp = DuelPlayer(make_duel(*pair), seed=self.rng.randrange(1 << 30))
            dp.start(view.side)
            self.players[key] = dp
        dp = self.players[key]
        dp.foe_energy = belief.counter.energy.get(sp.id, 0)
        return dp

    def _their_moves(self, sid: str, belief: Belief, incoming: Move | None):
        """Their moveset: what's been seen, filled in with the belief's most likely, and holding
        `incoming` (the move they're throwing at you now) if there is one."""
        weights: dict = {}
        for p, w in zip(belief.particles, belief.weights):
            if sid in p.moves:
                weights[p.moves[sid]] = weights.get(p.moves[sid], 0.0) + w
        seen = belief.revealed.get(sid, {"fast": None, "charged": set()})
        if weights:
            fast, charged = max(weights, key=weights.get)
        else:
            fast, charged = seen["fast"], tuple(seen["charged"])
        fast = seen["fast"] or fast
        charged = list(dict.fromkeys(sorted(seen["charged"]) + [c for c in charged if c in self.gd.moves]))[:2]
        if incoming is not None and incoming.id not in charged:
            charged = [incoming.id] + [c for c in charged if c != incoming.id][:1]
        return fast, tuple(charged)


class Planner:
    def __init__(self, gd: GameData, prior: TeamPrior, rollouts: int = 12, particles: int = 200,
                 styles: tuple[str, ...] = STYLES, eps: float = 0.1, rollout_style: str = "baiter",
                 seed: int | None = None, oracle: tuple[TeamSpec, str] | None = None, name: str = "planner",
                 z: float = 1.0, margin_weight: float = 0.2, switch_at: str = "any",
                 rollout_catch: bool = True, timing: bool = True, z_extra: float = 3.0, farm: bool = True,
                 endgame: bool = False, farm_rollouts: bool = True, hold: bool = True, mirror_eps: float = 0.0,
                 z_switch: float | None = None, time_limit: float | None = None, hp_bar: int | None = None,
                 spread: float = 0.0, hold_slack: int = 0):
        """`styles` are the opponents the belief weighs; "mirror" is one who plays like this
        planner's own default policy. With `endgame`, a 1v1 (one Pokémon left each) is played by
        the exact solver instead (_Endgame). With `farm_rollouts`, both sides in its rollouts farm
        down when that's plainly right (_Farmer). With `hold`, both sides in its rollouts hold a
        knockout for extra farm when they can still throw first (_Holder, which counts CMP), and so
        does the planner itself whenever that's safe on every likely version of your side.
        `hold_slack`: how many more fast moves of its own the planner's hold must survive, still
        throwing first (_Holder's `slack`; its rollouts are as before). For the phone, where a
        throw goes one fast move late now and then and a hold to the last safe turn then faints
        with its knockout unthrown (2026-12-11, 184251: Vigoroth at 12 HP held Rock Slide on Altaria).
        `mirror_eps`: how often the "mirror" opponent in its rollouts chooses at random (_Noisy),
        so it isn't certain of your exact reply. `z_switch`: how many standard errors a switch (or
        a catch) must beat the default by, even at a key moment or in the pause (`z` by default);
        a noisy dozen rollouts otherwise switches into a bad matchup now and then. `time_limit`: the most
        seconds a decision may take, for real time. Its search stops early rather than run past it
        (_rounds), so decisions then depend on the computer's speed, not just the seed.

        `hp_bar` and `spread` are for a screen that shows their HP only as a bar, in `hp_bar` steps,
        and doesn't show their stats (screen.HPBar), so their HP is known only to within a step and their
        damage only roughly. Each round then draws the HP of each of their Pokémon from the step its bar
        shows, and their attack and defense from within ±`spread` of what the data says (_blur). A hold
        for extra farm must be sure for the top of the step and the strongest draw."""
        self.mirror_eps = mirror_eps
        self.farm_rollouts, self.hold, self.hold_slack = farm_rollouts, hold, hold_slack
        if switch_at not in SWITCH_AT:
            raise ValueError(f"switch_at must be one of {SWITCH_AT}")
        self.switch_at = switch_at
        self.farm = farm   # weigh farming down (fast moves only until their Pokémon goes down) every free turn
        self.rollout_catch = rollout_catch
        self.last_charged = -10   # turn of the last charged move either side threw
        self.gd, self.prior = gd, prior
        self.rollouts, self.particles, self.styles, self.eps = rollouts, particles, styles, eps
        self.rollout_style = rollout_style
        self.timing = timing
        self.default = self._ours(seed)
        self.z, self.z_extra, self.margin_weight = z, z_extra, margin_weight
        self.z_switch = z if z_switch is None else z_switch
        self.rng = random.Random(seed)
        self.oracle = oracle
        self.name = name
        self.belief: Belief | None = None
        self.decisions = 0
        self.endgame = _Endgame(gd, seed) if endgame else None
        self._blind: Move | None = None   # while deciding a shield: each rollout draws the incoming move
        self._throw: Move | None = None   # the move drawn for the rollout being played
        self.time_limit = time_limit
        self._deadline: float | None = None   # when the decision being made must be done (time_limit)
        self.hp_bar, self.spread = hp_bar, spread
        self._spreads: dict = {}

    def _ours(self, seed):
        """Our default policy (also our rollout policy): the rollout style, throwing on good timing."""
        base = Heuristic(self.rollout_style, eps=0.0, seed=seed)
        return Timed(base) if self.timing else base

    # Match hooks --------------------------------------------------------------------------

    def start(self, side: int) -> None:
        self.side = side
        self.last_charged = -10
        seed = self.rng.randrange(1 << 30)
        if self.oracle:
            self.belief = Oracle(self.gd, self.prior, side, *self.oracle, seed=seed)
        else:
            self.belief = Belief(self.gd, self.prior, side, self.particles, self.styles, self.eps, seed=seed)

    def observe(self, events) -> None:
        for e in events:
            if e.kind == "charged":
                self.last_charged = e.turn
        self.belief.observe(events)

    def before_turn(self, view) -> None:
        """Called at the start of every turn (Battle.play): the belief keeps the battle as you see
        it then, to score the opponent's choices this turn under the learned model."""
        self.belief.before_turn(view)

    # Decisions ----------------------------------------------------------------------------

    def may_switch(self, view: View) -> bool:
        if not view.can_switch:
            return False
        if self.switch_at == "any" or max(view.me.entered, view.foe_entered) >= view.turn - 2:
            return True
        return self.switch_at != "start" and view.pause

    def catch_window(self, view: View) -> bool:
        """Their counted energy is within one fast move of the cheapest charged move they might have."""
        if self.switch_at not in ("catch", "any") or not view.can_switch:
            return False
        sid = view.foe_species.id
        costs = [self.gd.moves[m].energy for m, w in self.belief.moves_posterior(sid) if w > 0 and m in self.gd.moves]
        fast = view.foe_seen().get(sid, {}).get("fast")
        gain = fast.energy_gain if fast else max(m.energy_gain for m in self.gd.moves.values())
        return bool(costs) and self.belief.counter.energy.get(sid, 0) + gain >= min(costs)

    def key_moment(self, view: View) -> bool:
        """A turn where the mechanics make a switch natural: a new matchup, or the pause after a
        charged move (a 0-turn switch)."""
        if max(view.me.entered, view.foe_entered) >= view.turn - 2:
            return True
        return self.switch_at != "start" and view.pause

    def likely_battles(self, view: View, k: int = 6) -> list[Battle]:
        """The battle filled in from the k likeliest particles with different moves for the
        Pokémon they have out (its moves decide most of what it can do this matchup)."""
        sid, seen, out = view.foe_species.id, set(), []
        for _, p in sorted(zip(self.belief.weights, self.belief.particles), key=lambda wp: -wp[0]):
            key = p.moves.get(sid)
            if key in seen:
                continue
            seen.add(key)
            b = self.belief.determinize(view, p)
            if self.hp_bar or self.spread:
                self._blur(b, worst=True)
            out.append(b)
            if len(out) == k:
                break
        return out

    def _blur(self, b: Battle, worst: bool = False) -> None:
        """What a bar leaves open about their side, drawn for one round (hp_bar, spread): the HP of each
        of their Pokémon with a part-full bar, from within the step it shows, and their attack and
        defense, from five levels across ±spread. `worst`: the top of the step and the strongest
        draw, for a decision that must hold whatever they turn out to be."""
        foe = b.sides[1 - self.side]
        for m in foe.mons:
            full = m.species.hp
            if self.hp_bar and 0 < m.hp < full:
                half = full / (2 * self.hp_bar)
                top = min(full, m.hp + half)
                m.hp = int(top) if worst else max(1, round(self.rng.uniform(m.hp - half, top)))
            if self.spread:
                i, j = (4, 4) if worst else (self.rng.randrange(5), self.rng.randrange(5))
                key = (m.species.id, m.form, i, j)   # a form (Aegislash, Minior) has stats of its own
                sp = self._spreads.get(key)
                if sp is None:
                    a, d = (1 + (i - 2) / 2 * self.spread), (1 + (j - 2) / 2 * self.spread)
                    sp = self._spreads[key] = dataclasses.replace(m.species, atk=m.species.atk * a,
                                                                  def_=m.species.def_ * d)
                m.species = sp

    def holds(self, view: View, careful: bool = True) -> bool:
        """Hold a knockout for extra farm now (_Holder): the throw is a sure knockout and they can't
        throw first or knock it out before it, whatever their moves turn out to be; `careful`, nor
        switch out. Careful holds are played without rollouts: holding can't be worse.

        A view that leaves their fast move's timing open (the phone bridge's ScreenView: `phase_odds`,
        [(turns until they're free, weight)], and the foe_timer it gives follows `busy`) must hold at
        each of those timings, as it must whatever their moves, not at the likeliest alone
        (2026-12-10, 151131: Ferrothorn's timing was 95/2/3)."""
        if not self.hold or view.foe_shields or view.foe_remaining <= 1 or not self.belief.particles:
            return False
        if not any(view.mon.energy >= c.energy for c in view.mon.charged):
            return False
        self.belief.see(view)
        slack = getattr(self, "hold_slack", 0)
        phases = sorted({p for p, w in getattr(view, "phase_odds", ()) if w > 0}) if hasattr(view, "busy") else []
        if not phases:
            return sure_hold(self.likely_battles(view), view.side, careful, slack)
        busy = view.busy
        try:
            for view.busy in phases:
                if not sure_hold(self.likely_battles(view), view.side, careful, slack):
                    return False
            return True
        finally:
            view.busy = busy

    def _start_clock(self) -> None:
        """The search stops 5% short of the time limit, leaving the rest for the work after it."""
        self._deadline = time.perf_counter() + 0.95 * self.time_limit if self.time_limit else None

    def _rounds(self, n: int):
        """range(n), the rounds of rollouts, except that with a time limit it stops before a round
        that would run past the deadline (going by the slowest round so far)."""
        if self._deadline is None:
            yield from range(n)
            return
        slowest = 0.0
        for k in range(n):
            start = time.perf_counter()
            if start + slowest > self._deadline:
                return
            yield k
            slowest = max(slowest, time.perf_counter() - start)

    def act(self, view: View) -> tuple[str, int]:
        self._start_clock()
        if view.pause:
            return self.pause_choice(view)
        if self.endgame and not self.oracle:
            dp = self.endgame.player(view, self.belief)
            if dp is not None and dp.rhythm(view) is not None:   # else out of the solution's step
                return dp.act(view)
        if self.holds(view):
            return FAST
        legal = view.legal_actions()
        cands = undominated(view, [a for a in legal if a[0] == "fast" or a[0] == "charged"])
        switches = [a for a in legal if a[0] == "switch"]
        if switches and self.key_moment(view):
            cands += switches
        if switches and self.catch_window(view):
            cands += [a for a in switches if a not in cands] + [("catch", a[1]) for a in switches]
        zs = [self.z] * len(cands)
        if self.switch_at == "any":
            # Every legal action, every free turn. Switching or waiting at any other moment is rarely
            # right, so it has to clear a higher bar: with a dozen noisy rollouts at every turn, a
            # plain one-standard-error test would wander off the default by chance.
            extra = [a for a in switches + [WAIT] if a not in cands]
            cands += extra
            zs += [self.z_extra] * len(extra)
        if self.farm and len(cands) > 1:   # the farm-down line: fast moves until their Pokémon in now goes down
            cands.append(FARM)
            zs.append(self.z)
        if len(cands) == 1:
            return FAST
        default = self.default.act(view)
        if default[0] == "charged" and self.holds(view, careful=False):
            default = FAST   # hold the knockout unless the rollouts say they'd switch it out
        if default not in cands:
            cands.append(default)
            zs.append(self.z)
        zs = [max(z, self.z_switch) if c[0] in ("switch", "catch") else z for c, z in zip(cands, zs)]
        best = self._best(view, cands, lambda b, a, ctrls: None, cands.index(default), first=True, zs=zs)
        return WAIT if best[0] == "catch" else FAST if best[0] == "farm" else best

    def pause_choice(self, view: View) -> tuple[str, int]:
        """The pause after a charged move: switch now, free (the Pokémon coming in plays the next
        turn, and they see it before choosing theirs), or stay (WAIT). They choose at the same time."""
        if not self.key_moment(view):
            return WAIT
        cands = view.legal_actions()
        default = self.default.act(view)
        if default not in cands:
            default = WAIT
        zs = [self.z_switch if c[0] == "switch" else self.z for c in cands]
        return self._best(view, cands, lambda b, a, ctrls: None, cands.index(default), first=True, zs=zs)

    def shield(self, view: View, move: Move) -> bool:
        """Blind, as you decide it: `move` (the one really coming) only says what they paid. Each
        rollout draws the move from those that version of them could afford and would throw."""
        if view.me.shields == 0 or view.mon.form == "disguised":
            return False
        self._start_clock()
        self.belief.see(view)
        if self.endgame and not self.oracle:
            dp = self.endgame.player(view, self.belief)
            if dp is not None:   # the exact solution, as if their hardest affordable hit were coming
                return dp.shield(view, self._worst(view, list(dp.duel.f[1 - view.side].charged)))
        mine = view.queued_after   # your own charged move this turn, when theirs won CMP

        def apply(b: Battle, choice: bool, ctrls) -> None:
            take_throw(b, view.side, self._throw, choice, ctrls, mine)

        self._blind = move
        try:
            return self._best(view, [False, True], apply, int(self._blind_default(view)))
        finally:
            self._blind = None

    def _affordable(self, view: View, moves: list) -> list:
        """Their moves they had the energy for (counted, before this throw), or the cheapest."""
        energy = self.belief.counter.energy.get(view.foe_species.id, 0)
        return [m for m in moves if m.energy <= energy] or sorted(moves, key=lambda m: m.energy)[:1]

    def _worst(self, view: View, moves: list) -> Move:
        """The hardest hit among `moves` they could have afforded."""
        return max(self._affordable(view, moves),
                   key=lambda m: damage(m, view.foe_species, view.mon.species, view.foe_stages[0], view.mon.def_stage))

    def _blind_default(self, view: View) -> bool:
        """The default play's shield, blind: as if the hardest hit of their likely moves they could
        afford were coming."""
        likely = [view.foe_in_form(self.gd.moves[m]) for m, w in self.belief.moves_posterior(view.foe_species.id)
                  if w > 0 and m in self.gd.moves]
        if not likely:
            return view.mon.hp < 0.5 * view.mon.max_hp
        hit = damage(self._worst(view, likely), view.foe_species, view.mon.species, view.foe_stages[0], view.mon.def_stage)
        return shield_prob(self.rollout_style, ShieldContext(view.mon.hp, view.mon.max_hp, hit, view.me.shields), 0.0) > 0.5

    def _their_throw(self, view: View, p) -> Move:
        """Which move they threw, in hypothesis p: what p's style (the default play, for the mirror or
        learned opponent) throws in that spot, or, as often as it chooses at random, any move it
        could afford."""
        sid = view.foe_species.id
        moves = [self.gd.moves[c] for c in p.moves.get(sid, (None, ()))[1] if c in self.gd.moves]
        if not moves:
            return self._blind
        options = self._affordable(view, moves)
        style = p.style if p.style in STYLES else self.rollout_style
        eps = self.mirror_eps if p.style == "mirror" else self.eps
        if self.rng.random() >= eps:
            energy = min(self.belief.counter.energy.get(sid, 0), MAX_ENERGY)
            fast = damage(view.mon.fast, view.mon.species, view.foe_species, view.mon.atk_stage, view.foe_stages[1])
            ctx = ThrowContext(view.foe_species, tuple(options), max(energy, max(m.energy for m in options)),
                               view.foe_stages[0], view.mon.species, view.mon.hp, view.mon.def_stage, view.me.shields,
                               view.foe_hp, fast)
            i = preferred_throw(style, ctx)
            if i is not None:
                return options[i]
        return self.rng.choice(options)

    def _incoming(self, view: View, p, incoming: Move | None) -> Move | None:
        """The charged move coming in, in one rollout: `incoming`, or while deciding a shield blind,
        one drawn for hypothesis p (and kept for the rollout's `apply`)."""
        if self._blind is None:
            return incoming
        self._throw = self._their_throw(view, p)
        return self._throw

    def replace(self, view: View) -> int:
        bench = view.me.bench()
        if len(bench) == 1:
            return bench[0]
        self._start_clock()
        default = bench.index(self.default.replace(view))
        return self._best(view, bench, lambda b, i, ctrls: b.finish_replace(view.side, i, ctrls), default)

    # Rollouts -----------------------------------------------------------------------------

    def _controllers(self, first, seed: int, style: str, b: Battle):
        mine = self._rollout_policy(seed, style, b)
        if first is not None and first[0] == "catch":
            mine = _First(WAIT, _Catch(first[1], mine, b, self.side, style))
        elif first is not None and first[0] == "farm":
            mine = _Farm(mine, b, self.side)
        elif first is not None:
            mine = _First(first, mine)
        theirs = self._theirs(seed, style, b)
        return [mine, theirs] if self.side == 0 else [theirs, mine]

    def _rollout_policy(self, seed: int, style: str, b: Battle):
        """Our side's rollout policy in one rollout."""
        mine = self._ours(seed)
        if self.rollout_catch and self.switch_at in ("catch", "any"):
            mine = _Catcher(mine, b, self.side, style)
        return self._wrap(mine, b, self.side)

    def _wrap(self, policy, b: Battle, side: int):
        """Farming down and holding a knockout, for either side in a rollout (farm_rollouts, hold)."""
        if self.hold:
            policy = _Holder(policy, b, side)
        return _Farmer(policy, b, side) if self.farm_rollouts else policy

    def _theirs(self, seed: int, style: str, b: Battle):
        """The opponent in one rollout: farming down when that's plainly right (farm_rollouts), and
        holding a knockout for extra farm (hold), as anyone playing well does, whatever their style."""
        return self._wrap(self._their_policy(seed, style, b), b, 1 - self.side)

    def _their_policy(self, seed: int, style: str, b: Battle):
        """The sampled style, the learned model, or "mirror": the policy this planner itself plays
        by default (credible baits, throw timing, catching)."""
        if style == "mirror":
            theirs = Heuristic(self.rollout_style, eps=0.0, seed=seed + 1)
            if self.timing:
                theirs = Timed(theirs)
            if self.rollout_catch and self.switch_at in ("catch", "any"):
                theirs = _Catcher(theirs, b, 1 - self.side, self.rollout_style)
            return _Noisy(theirs, self.mirror_eps, seed + 2) if self.mirror_eps else theirs
        if style == "learned":   # the model fitted on your recorded opponents (opponent_model)
            from .opponent_model import Learned, default_model
            model = default_model()
            if model is None:
                raise RuntimeError("no opponent model: run python3 -m experiments.opponent_model first")
            return Learned(model, b, 1 - self.side, seed + 1)
        return Heuristic(style, eps=self.eps, seed=seed + 1)

    def _value(self, b: Battle) -> float:
        hp = [sum(m.hp for m in side.mons) / sum(m.max_hp for m in side.mons) for side in b.sides]
        return b.reward(self.side) + self.margin_weight * (hp[self.side] - hp[1 - self.side])

    def outcomes(self, view: View, cands: list, apply=None, first: bool = False,
                 incoming: Move | None = None, rollouts: int | None = None,
                 keep: dict | None = None) -> list[list[float]]:
        """For each candidate, its rollout results as wins (1, ½ for a tie, 0), on the same
        sampled hypotheses and seeds for every candidate: a win-probability estimate of each
        action, for judging decisions rather than making them. Calling it again draws new
        rollouts, so results can be added up. (`keep` lets a planner that learns as it rolls
        out, like POMCP, carry on from an earlier call on the same decision.)"""
        self.belief.see(view)
        apply = apply or (lambda b, a, ctrls: None)
        out = [[] for _ in cands]
        for _ in range(rollouts or self.rollouts):
            p = self.belief.sample(self.rng)
            seed = self.rng.randrange(1 << 30)
            root = self.belief.determinize(view, p, incoming=self._incoming(view, p, incoming))
            for j, c in enumerate(cands):
                b = root.clone(seed)
                ctrls = self._controllers(c if first else None, seed, p.style, b)
                apply(b, c, ctrls)
                b.play(ctrls)
                out[j].append({1: 1.0, 0: 0.5, -1: 0.0}[b.reward(self.side)])
        return out

    def _best(self, view: View, cands: list, apply, default: int, first: bool = False,
              incoming: Move | None = None, zs: list[float] | None = None):
        self.decisions += 1
        self.belief.see(view)   # an opponent that 0-turn switched in this turn is already on screen
        values = self._values(view, cands, apply, first, incoming)
        if self._deadline is not None and len(values[default]) < 2:
            return cands[default]   # out of time before two rounds: too few to beat the default
        best, best_gain = default, 0.0
        for j in range(len(cands)):
            if j == default:
                continue
            diffs = [a - d for a, d in zip(values[j], values[default])]
            mean = sum(diffs) / len(diffs)
            se = (sum((x - mean) ** 2 for x in diffs) / max(len(diffs) - 1, 1) / len(diffs)) ** 0.5
            if mean > (zs[j] if zs else self.z) * se and mean > best_gain:
                best, best_gain = j, mean
        return cands[best]

    def _values(self, view: View, cands: list, apply, first: bool, incoming: Move | None) -> list[list[float]]:
        """Each candidate's rollout values, on common hypotheses and seeds."""
        values = [[] for _ in cands]
        for _ in self._rounds(self.rollouts):
            p = self.belief.sample(self.rng)
            seed = self.rng.randrange(1 << 30)
            root = self.belief.determinize(view, p, incoming=self._incoming(view, p, incoming))
            for j, c in enumerate(cands):
                b = root.clone(seed)
                ctrls = self._controllers(c if first else None, seed, p.style, b)
                apply(b, c, ctrls)
                b.play(ctrls)
                values[j].append(self._value(b))
        return values
