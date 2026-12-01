"""POMCP-style planning: the rollout planner, with a search tree over your later decisions.

The rollout planner (planner.py) looks one decision ahead. It tries each option now and then
plays the fixed rollout policy for both sides to the end, so an option is valued as "this now,
then the rollout policy", not "this now, then play well". More rollouts make that estimate less
noisy but no less biased. An option whose payoff depends on what you do afterwards (a lead
switch that sets up a shield bait, a hold that sets up a farm down) is undervalued.

POMCP (Silver and Veness, 2010) grows a search tree from the current belief instead. Each
simulation samples a full hidden state from the particle belief, plays down the tree choosing
actions with UCB1, adds one node where it leaves the tree, finishes with the rollout policy,
and backs the result up the path. Decisions further down are conditioned on what was observed
on the way, so the tree learns how to follow up each option.

Here:
- **The root is the rollout planner's.** Every root option is played on the same sampled
  hypothesis and seed in each round (common random numbers), and the choice is the same z-test
  against the default policy. Only what happens after the first decision changes: your later
  decisions follow the tree, one per option, while it has visits there, then the rollout
  policy. With `depth=0` this is exactly the rollout planner.
- **Nodes are decisions that matter,** not every half-second turn: a free turn where a
  charged move is affordable, a switch moment (a new matchup or the pause after a charged
  move, where a switch is free), or a catch
  window (their counted energy within one fast move of a throw), plus shield prompts and
  replacements. Between them, fast moves. That keeps a battle to tens of nodes, not hundreds.
- **Observations are what's on screen at the next decision,** coarsened so that similar
  positions share a node: who's in on both sides, shields, HP in quarters, which charged moves
  are affordable, whether a switch is possible, whether their throw is near. Exact energy and
  damage would make every node unique.
- **The opponent is part of the simulation,** played by each particle's style (or the learned
  model), as in the rollouts. So this is planning against the belief about them, not a
  game-theoretic search.
- **The tree starts as the rollout policy and moves off it on evidence.** Actions are chosen
  by PUCT (as in AlphaZero): Q(a) + c·P(a)·√N / (1 + n(a)), with prior P = `lean` on the
  rollout policy's choice and the rest shared by the others. An action not tried yet counts as
  the node's mean value less `fpu`. Plain UCB1 would try every action once at every node,
  and with a few dozen visits a node, those tries (a random switch, say) would drag down the
  value of the option at the root. Values are the rollout planner's: ±1 for the result, plus
  the HP margin.

`POMCPBoth` grows a second tree, over your decisions. Your charged-move decisions in a
simulation (keep fast moving or throw, which move, and shield or not, without knowing which
move is coming) follow it instead of a model of how you play, and it picks what's worst for the
bot, so the search works out your best replies along with its own. With `all_decisions`, your
switches (the free ones in the pause after a charged move too), waits to catch a throw and picks
after a faint are in it too. Each tree is keyed by its
own side's view, so a choice never depends on one the other side makes on the same turn. Your
other decisions, and both sides' play past the trees, are the mirror opponent's default play. Its
own shield decisions are blind as well: each simulation draws the move you threw from the ones
your counted energy allowed.
"""
from __future__ import annotations

import math

from .battle import FAST, WAIT, Battle, View
from .gamedata import Move, damage
from .planner import Planner, _Catch, _Farm, _First, next_throw, take_throw
from .policies import ThrowContext, preferred_throw


class _ActionNode:
    __slots__ = ("n", "total", "children")

    def __init__(self):
        self.n, self.total, self.children = 0, 0.0, {}

    @property
    def q(self) -> float:
        return self.total / self.n if self.n else 0.0


class _DecisionNode:
    __slots__ = ("n", "total", "actions")

    def __init__(self):
        self.n, self.total, self.actions = 0, 0.0, {}


def _quarter(hp: int, max_hp: int) -> int:
    return 0 if hp <= 0 else 1 + min(3, 4 * hp // max(max_hp, 1))


def _seen(view: View) -> tuple:
    """What's on screen that matters for the next decision, coarsened."""
    me, mon = view.me, view.mon
    return (mon.species.id, view.foe_species.id, me.shields, view.foe_shields,
            _quarter(mon.hp, mon.max_hp), _quarter(view.foe_hp, view._b.sides[1 - view.side].mon.max_hp),
            me.remaining(), view.foe_remaining)


class _TreeCtl:
    """Our side in one simulation: decisions follow the search tree while it has visits there,
    then the rollout policy."""

    sign = 1.0   # the side whose value the tree's choices raise: ours (+1), or theirs (−1)

    def __init__(self, search: "POMCP", root: _ActionNode, battle: Battle, style: str, rollout):
        self.s, self.b, self.style, self.rollout = search, battle, style, rollout
        self.at = root            # the action node whose consequences we're in
        self.path = [root]        # every node this simulation passed through, for the backup
        self.depth = 0
        self.live = search.max_depth > 0

    def _choose(self, key, cands, default):
        """The tree's choice at a decision point, or None for the rollout policy's."""
        if not self.live or len(cands) < 2:
            return None
        node = self.at.children.get(key)
        if node is None:
            # New: add it, take the rollout policy's action there, and roll out from it.
            node = self.at.children[key] = _DecisionNode()
            node.n = 1
            self.at = node.actions[default] = _ActionNode()
            self.path += [node, self.at]
            self.live = False
            return None
        mean = node.total / node.n
        node.n += 1
        root_n = math.sqrt(node.n)
        others = (1 - self.s.lean) / (len(cands) - 1)
        cands = [default] + [a for a in cands if a != default]

        def score(a):
            an = node.actions.get(a)
            q = self.sign * an.q if an is not None and an.n else self.sign * mean - self.s.fpu
            return q + self.s.c * (self.s.lean if a == default else others) * root_n / (1 + (an.n if an else 0))

        choice = max(cands, key=score)
        self.at = node.actions.setdefault(choice, _ActionNode())
        self.path += [node, self.at]
        self.depth += 1
        if self.depth >= self.s.max_depth:
            self.live = False
        return choice

    def _pause(self, view, default, key):
        """The pause after a charged move: switch for free or stay, from the tree."""
        legal = view.legal_actions()
        if default not in legal:
            default = WAIT
        choice = self._choose((key, _seen(view)), legal, default)
        return default if choice is None else choice

    def act(self, view):
        default = self.rollout.act(view)
        if not self.live:
            return default
        if view.pause:
            return self._pause(view, default, "pause")
        legal = view.legal_actions()
        cands = [a for a in legal if a[0] in ("fast", "charged")]
        switches = [a for a in legal if a[0] == "switch"]
        moment = max(view.me.entered, view.foe_entered) >= view.turn - 2
        near = bool(switches) and next_throw(self.b, 1 - view.side, self.style) is not None
        if switches and (moment or near):
            cands += switches
        if near:
            cands.append(WAIT)
        if len(cands) < 2:
            return default
        if default not in cands:
            cands.append(default)
        key = ("act", _seen(view), tuple(a[1] for a in cands if a[0] == "charged"), bool(switches), near)
        choice = self._choose(key, cands, default)
        return default if choice is None else choice

    def shield(self, view, move: Move):
        default = self.rollout.shield(view, move)
        if not self.live or view.me.shields == 0:
            return default
        choice = self._choose(("shield", move.id, _seen(view)), [False, True], bool(default))
        return default if choice is None else choice

    def replace(self, view):
        default = self.rollout.replace(view)
        bench = view.me.bench()
        if not self.live or len(bench) < 2:
            return default
        choice = self._choose(("replace", _seen(view), tuple(view.me.mons[i].species.id for i in bench)),
                              bench, default)
        return default if choice is None else choice


class _FoeTreeCtl(_TreeCtl):
    """Your side in one simulation: your charged-move decisions (fast move or throw, which move,
    shield or not) follow your own tree, which picks what's worst for us, while it has visits there;
    everything else is your rollout policy. A shield is keyed without the move, so it's chosen not
    knowing which is coming. With `everything`, your switches, waits and picks are in the tree too."""

    sign = -1.0

    def __init__(self, search, root, battle, style, rollout, everything: bool = False):
        super().__init__(search, root, battle, style, rollout)
        self.everything = everything

    def act(self, view):
        default = self.rollout.act(view)
        if not self.live:
            return default
        if view.pause:   # your free switch after a charged move: in your tree only with `everything`
            return self._pause(view, default, "foe-pause") if self.everything else default
        legal = view.legal_actions()
        cands = [a for a in legal if a[0] in ("fast", "charged")]
        near = False
        if self.everything:
            switches = [a for a in legal if a[0] == "switch"]
            moment = max(view.me.entered, view.foe_entered) >= view.turn - 2
            near = bool(switches) and next_throw(self.b, 1 - view.side, self.s.rollout_style) is not None
            if switches and (moment or near):
                cands += switches
            if near:
                cands.append(WAIT)
        if len(cands) < 2:
            return default
        if default not in cands:
            cands.append(default)
        key = ("foe-act", _seen(view), tuple(a[1] for a in cands if a[0] == "charged"), near)
        choice = self._choose(key, cands, default)
        return default if choice is None else choice

    def shield(self, view, move: Move):
        default = self.rollout.shield(view, move)
        if not self.live or view.me.shields == 0 or view.mon.form == "disguised":
            return default
        choice = self._choose(("foe-shield", _seen(view)), [False, True], bool(default))
        return default if choice is None else choice

    def replace(self, view):
        default = self.rollout.replace(view)
        bench = view.me.bench()
        if not self.everything or not self.live or len(bench) < 2:
            return default
        choice = self._choose(("foe-replace", _seen(view), tuple(view.me.mons[i].species.id for i in bench)),
                              bench, default)
        return default if choice is None else choice


class _Paths:
    """Both trees' paths in one simulation, for the backup."""

    def __init__(self, *trees):
        self.trees = trees

    @property
    def path(self) -> list:
        return [node for t in self.trees for node in t.path]


class _Handoff:
    """Under a catch: its fast moves are the rollout policy's; once it's done, the tree's."""

    def __init__(self, tree: _TreeCtl, rollout):
        self.tree, self.rollout, self.catch = tree, rollout, None

    def act(self, view):
        return self.tree.act(view) if self.catch is None or self.catch.slot is None else self.rollout.act(view)

    def shield(self, view, move):
        return self.tree.shield(view, move)

    def replace(self, view):
        return self.tree.replace(view)


class POMCP(Planner):
    """The rollout planner with a search tree over your later decisions (see the module docs).
    `rollouts` is the number of rounds: each root option is played once a round, as in the
    rollout planner, so the cost per decision is about the same."""

    def __init__(self, *args, depth: int = 8, c: float = 1.0, lean: float = 0.5, fpu: float = 0.1, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_depth, self.c, self.lean, self.fpu = depth, c, lean, fpu

    def _tree_controllers(self, first, root: _ActionNode, seed: int, style: str, b: Battle):
        rollout = self._rollout_policy(seed, style, b)
        tree = _TreeCtl(self, root, b, style, rollout)
        if first is not None and first[0] == "catch":
            hand = _Handoff(tree, rollout)
            hand.catch = _Catch(first[1], hand, b, self.side, style)
            mine = _First(WAIT, hand.catch)
        elif first is not None and first[0] == "farm":
            mine = _Farm(tree, b, self.side)
        elif first is not None:
            mine = _First(first, tree)
        else:
            mine = tree
        theirs = self._theirs(seed, style, b)
        return ([mine, theirs] if self.side == 0 else [theirs, mine]), tree

    def _playouts(self, view, cands, apply, first, incoming, n, roots, score):
        out = [[] for _ in cands]
        for _ in range(n):
            p = self.belief.sample(self.rng)
            seed = self.rng.randrange(1 << 30)
            start = self.belief.determinize(view, p, incoming=incoming)
            for j, c in enumerate(cands):
                b = start.clone(seed)
                ctrls, tree = self._tree_controllers(c if first else None, roots[j], seed, p.style, b)
                apply(b, c, ctrls)
                b.play(ctrls)
                v = self._value(b)
                for node in tree.path:
                    node.n += 1
                    node.total += v
                out[j].append(score(b, v))
        return out

    def _values(self, view, cands, apply, first, incoming):
        roots = [_ActionNode() for _ in cands]
        return self._playouts(view, cands, apply, first, incoming, self.rollouts, roots, lambda b, v: v)

    def outcomes(self, view, cands, apply=None, first=False, incoming=None, rollouts=None, keep=None):
        self.belief.see(view)
        if keep is not None:
            roots = keep.setdefault("roots", [_ActionNode() for _ in cands])
        else:
            roots = [_ActionNode() for _ in cands]
        win = {1: 1.0, 0: 0.5, -1: 0.0}
        return self._playouts(view, cands, apply or (lambda b, a, ctrls: None), first, incoming,
                              rollouts or self.rollouts, roots, lambda b, v: win[b.reward(self.side)])


class POMCPBoth(POMCP):
    """POMCP with a second tree over your decisions (see the module): your charged-move decisions,
    and with `all_decisions` your switches and picks too, come from the search instead of a model
    of you. Its own shields are blind to which move is coming."""

    def __init__(self, *args, all_decisions: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.all_decisions = all_decisions
        self._foe_root = _ActionNode()
        self._blind: Move | None = None   # set while deciding a shield: draw the incoming move per simulation

    def _tree_controllers(self, first, root, seed, style, b):
        ctrls, tree = super()._tree_controllers(first, root, seed, style, b)
        foe = 1 - self.side
        theirs = _FoeTreeCtl(self, self._foe_root, b, style, ctrls[foe], self.all_decisions)
        ctrls[foe] = theirs
        return ctrls, _Paths(tree, theirs)

    def outcomes(self, view, cands, apply=None, first=False, incoming=None, rollouts=None, keep=None):
        self._foe_root = keep.setdefault("foe", _ActionNode()) if keep is not None else _ActionNode()
        return super().outcomes(view, cands, apply, first, incoming, rollouts, keep)

    def _values(self, view, cands, apply, first, incoming):
        self._foe_root = _ActionNode()
        if self._blind is None:
            return super()._values(view, cands, apply, first, incoming)
        # A shield decision, not knowing which move is coming: each simulation draws the move.
        roots = [_ActionNode() for _ in cands]
        out = [[] for _ in cands]
        mine = view.queued_after
        for _ in range(self.rollouts):
            p = self.belief.sample(self.rng)
            seed = self.rng.randrange(1 << 30)
            move = self._their_throw(view, p)
            start = self.belief.determinize(view, p, incoming=move)
            for j, c in enumerate(cands):
                b = start.clone(seed)
                ctrls, paths = self._tree_controllers(None, roots[j], seed, p.style, b)
                take_throw(b, view.side, move, c, ctrls, mine)
                b.play(ctrls)
                v = self._value(b)
                for node in paths.path:
                    node.n += 1
                    node.total += v
                out[j].append(v)
        return out

    def _affordable(self, view, moves: list) -> list:
        """Their moves they had the energy for (counted, before this throw), or the cheapest."""
        energy = self.belief.counter.energy.get(view.foe_species.id, 0)
        return [m for m in moves if m.energy <= energy] or sorted(moves, key=lambda m: m.energy)[:1]

    def _their_throw(self, view, p) -> Move:
        """Which move they threw, in hypothesis p: what their default play throws in that spot, or,
        as often as the mirror opponent chooses at random, any move they could afford."""
        sid = view.foe_species.id
        moves = [self.gd.moves[c] for c in p.moves.get(sid, (None, ()))[1] if c in self.gd.moves]
        if not moves:
            return self._blind
        options = self._affordable(view, moves)
        if self.rng.random() >= self.mirror_eps:
            ctx = ThrowContext(view.foe_species, tuple(options), max(m.energy for m in options), view.foe_stages[0],
                               view.mon.species, view.mon.hp, view.mon.def_stage, view.me.shields)
            i = preferred_throw(self.rollout_style, ctx)
            if i is not None:
                return options[i]
        return self.rng.choice(options)

    def shield(self, view, move: Move) -> bool:
        if view.me.shields == 0 or view.mon.form == "disguised":
            return False
        self.belief.see(view)
        # Its default: shield as if the hardest hit they could afford were coming.
        sid = view.foe_species.id
        likely = [self.gd.moves[m] for m, w in self.belief.moves_posterior(sid) if w > 0 and m in self.gd.moves]
        options = self._affordable(view, likely) if likely else [move]
        worst = max(options, key=lambda m: damage(m, view.foe_species, view.mon.species, view.foe_stages[0], view.mon.def_stage))
        default = int(self.default.shield(view, worst))
        self._blind = move
        try:
            return self._best(view, [False, True], lambda b, c, ctrls: None, default)
        finally:
            self._blind = None
