"""The POMCP bot for real time in our arena and website: it thinks while the game waits.

In real time the arena waits out each turn (half a second, more after a charged move or a faint) and
then asks both players what they do. A bot with a time limit (`ms=`, planner.Planner) only starts
thinking once it's asked, so its thinking is added to the turn. `RealTime` thinks during the wait
instead: the arena calls `ponder(view, seconds)` while it waits, and the bot works on the decision
it will face when the turn comes:
- a free turn: its action this turn (the screen won't change before it's asked);
- the pause after a charged move: switch or stay, and then its action after the pause if nobody
  switches;
- the turns its own fast move still runs: its action once it ends, on the battle as it will be if
  the opponent keeps fast moving (`ahead`). That battle is played out from the belief's likeliest
  version of the opponent, and the search runs on a copy of the belief that has seen it happen.

Each decision's search so far (rollout values and both trees) is kept, keyed by everything on screen
and the opponent's counted energy. When it's asked, it answers from that search if the screen is
the one it worked on, taking at most `react` seconds more; an action it didn't foresee gets `react`
seconds from scratch. Shields and picks after a faint come in the middle of a turn, while the game
stops for them, so they get all their rounds: they don't have to fit in a turn. (`time_limit`, which the
arena's real time sets, doesn't apply to this bot.)

`rollouts` caps the rounds per decision, so given the time it decides as the regular bot does with
that many rollouts. Its decisions depend on how fast the computer is, not just the seed.
"""
from __future__ import annotations

import copy
import random
import time

from .battle import FAST, WAIT, View
from .pomcp import POMCPBoth, _ActionNode

MAX_AHEAD = 20   # turns a prediction may run (the longest fast move is 5)


class _Store:
    """One decision's search so far: each option's rollout values, its tree, and the opponent's."""

    __slots__ = ("values", "roots", "foe")

    def __init__(self, n: int):
        self.values = [[] for _ in range(n)]
        self.roots = [_ActionNode() for _ in range(n)]
        self.foe = _ActionNode()

    @property
    def rounds(self) -> int:
        return len(self.values[0])


class _Target:
    """A decision to think about while waiting: the view it will be made on, and the belief then
    (None: the bot's own, as it is now)."""

    __slots__ = ("view", "belief", "done")

    def __init__(self, view: View, belief=None):
        self.view, self.belief, self.done = view, belief, False


class _Unforeseen(Exception):
    """A prediction reached a shield or a pick: something other than fast moves would happen first."""


class _Assume:
    """Both sides in a prediction: stay in the pause, fast move when free."""

    def act(self, view):
        return WAIT if view.pause else FAST

    def shield(self, view, move):
        raise _Unforeseen

    def replace(self, view):
        raise _Unforeseen


def fork_belief(belief):
    """A copy of the belief that can observe events without changing the original (the game data,
    team prior and opponent model are shared: they don't change)."""
    c = copy.copy(belief)
    c.rng = random.Random()
    c.rng.setstate(belief.rng.getstate())
    c.counter = copy.copy(belief.counter)
    c.counter.energy = dict(belief.counter.energy)
    c.seen_order = list(belief.seen_order)
    c.revealed = {k: {"fast": v["fast"], "charged": set(v["charged"])} for k, v in belief.revealed.items()}
    c.particles = [p.copy() for p in belief.particles]
    c.weights = list(belief.weights)
    c.thrown, c.taken = copy.copy(belief.thrown), copy.copy(belief.taken)
    c._pre = dict(belief._pre)
    c._cache = {}
    return c


class RealTime(POMCPBoth):
    """POMCPBoth that thinks while the arena waits (see the module). `react`: the most seconds an
    action may take once it's asked (None: no limit, as turn by turn); shields and picks have none.
    `ahead`: think ahead through its own fast move and the pause."""

    def __init__(self, *args, react: float | None = 0.1, ahead: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        self.react, self.ahead = react, ahead
        self._stores: dict = {}
        self._turn = -1                 # the turn the stores were last cleared for
        self._plan = None               # (screen it was made for, [_Target])
        self._until: float | None = None   # while pondering: when this slice ends (perf_counter)
        self._kind = "act"
        self._store: _Store | None = None
        self._counts: tuple | None = None
        # Each decision it was asked: (kind, rounds ready when asked, rounds when it answered,
        # seconds it took). Rounds are None when there was nothing to search.
        self.asked: list[tuple] = []

    def start(self, side: int) -> None:
        super().start(side)
        self._stores, self._turn, self._plan = {}, -1, None

    # While the game waits ------------------------------------------------------------------

    def ponder(self, view: View, seconds: float) -> bool:
        """Think for up to `seconds` about the coming decisions. True if there's more to think about."""
        if self.belief is None:
            return False
        end = time.perf_counter() + seconds
        screen = self._screen(view)
        if self._plan is None or self._plan[0] != screen:
            self._forget(view.turn)
            self._plan = (screen, self._targets(view))
        for t in self._plan[1]:
            while not t.done:
                if time.perf_counter() >= end:
                    return True
                self._think(t, end)
        return False

    def _targets(self, view: View) -> list[_Target]:
        out = []
        if view.pause:   # switch or stay, now
            out.append(_Target(view))
        if not view.pause and view.me.busy_until <= view.turn:
            out.append(_Target(view))   # its action this turn
        elif self.ahead:
            later = self.foresee(view)
            if later is not None:
                out.append(_Target(*later))
        return out

    def foresee(self, view: View):
        """(view, belief) at its next action if both sides stay in any pause and fast move until then,
        or None if a charged move, a switch or a faint would come first (or it can't tell)."""
        belief = self.belief
        if not belief.particles:
            return None
        top = max(range(len(belief.weights)), key=belief.weights.__getitem__)
        b = belief.determinize(view, belief.particles[top])
        b.log = []
        hyp = fork_belief(belief)
        ctrls = [_Assume(), _Assume()]
        for _ in range(MAX_AHEAD):
            pausing = bool(b.pause)
            if not pausing:
                hyp.before_turn(View(b, self.side))
            start = len(b.log)
            try:
                b.step(ctrls)
            except _Unforeseen:
                return None
            new = b.log[start:]
            if b.done or any(e.kind != "fast" for e in new):
                return None
            hyp.observe(new)
            if not b.pause and b.sides[self.side].busy_until <= b.turn:
                later = View(b, self.side)
                hyp.before_turn(later)
                return later, hyp
        return None

    def _think(self, t: _Target, end: float) -> None:
        """Search t's decision until `end` or the rollout cap, adding to what's kept for it."""
        saved, decisions = self.belief, self.decisions
        if t.belief is not None:
            self.belief = t.belief
        self._until, self._kind, self._store = end, "act", None
        try:
            POMCPBoth.act(self, t.view)
        finally:
            self._until, self.belief, self.decisions = None, saved, decisions
        t.done = self._store is None or self._store.rounds >= self.rollouts

    def _forget(self, turn: int) -> None:
        """Drops the searches of turns gone by."""
        if turn != self._turn:
            self._stores = {k: v for k, v in self._stores.items() if k[1][0] >= turn}
            self._turn = turn

    # Asked ------------------------------------------------------------------------------

    def act(self, view):
        return self._asked("act", super().act, view)

    def shield(self, view, move):
        return self._asked("shield", super().shield, view, move)

    def replace(self, view):
        return self._asked("replace", super().replace, view)

    def _asked(self, kind: str, decide, view, *args):
        self._forget(view.turn)
        self._kind, self._counts = kind, None
        t0 = time.perf_counter()
        out = decide(view, *args)
        before, after = self._counts or (None, None)
        self.asked.append((kind, before, after, time.perf_counter() - t0))
        return out

    def _start_clock(self) -> None:
        if self._until is not None:
            self._deadline = self._until
        elif self._kind == "act":
            self._deadline = None if self.react is None else time.perf_counter() + self.react
        else:
            self._deadline = None   # a shield or a pick: the battle stops for it, so all its rounds

    # The search, kept per decision ----------------------------------------------------------

    def _screen(self, view: View) -> tuple:
        """Everything on screen and counted that a search starts from, turn first. A fast move that has
        already landed counts the same however its timers were left (they change nothing from here)."""
        me, c, bel = view.me, self.belief.counter, self.belief
        busy, due = max(me.busy_until, view.turn), (me.fast_due if me.fast_due >= view.turn else -1)
        seen = tuple(sorted((s, d["fast"].id if d["fast"] else None, tuple(sorted(d["charged"])),
                             view.foe_hp_of(s), view.foe_form_of(s)) for s, d in view.foe_seen().items()))
        return (view.turn, view.clock, view.pause, view.last_charged, view.queued_after,
                tuple((m.species.id, m.hp, m.energy, m.form, m.atk_stage, m.def_stage, m.thrown, m.taken)
                      for m in me.mons),
                me.active, me.shields, me.switch_timer, busy, due, me.entered,
                me.last_shielded, me.shielded_last,
                view.foe_species.id, view.foe_hp, view.foe_stages, view.foe_shields, view.foe_remaining,
                view.foe_entered, view.foe_timer, seen,
                tuple(sorted(c.energy.items())), c.switch_ready, tuple(sorted(bel.thrown.items())),
                bel.last_shielded, bel.shielded_last)

    def _values(self, view, cands, apply, first, incoming):
        key = (self._kind, self._screen(view), tuple(cands))
        st = self._stores.get(key)
        if st is None:
            st = self._stores[key] = _Store(len(cands))
        before = st.rounds
        self._foe_root = st.foe
        more = self._playouts(view, cands, apply, first, incoming, max(0, self.rollouts - before), st.roots,
                              lambda b, v: v)
        for kept, new in zip(st.values, more):
            kept += new
        self._store, self._counts = st, (before, st.rounds)
        return st.values
