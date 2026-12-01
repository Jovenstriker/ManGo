"""A player that plays each decision as a game against an opponent who plays their best, instead of
against a guess of how they play.

The rollout planner picks its best move against a model of you (four heuristic styles). Against a
player stronger than the model, that goes wrong: it picks moves that only pay off if you misplay.
This player assumes nothing about how you play:

  • Each free turn is a small simultaneous game. Rows are its options (fast move, each charged move
    it can afford, and switching or staying free at the moments that matter); columns are yours
    (fast move, your cheaper or bigger charged move if your counted energy allows it, a switch).
    Each pair is played out many times from the battle as it stands, both sides then playing the
    same default policy, and the game is solved for its equilibrium (`solve_game`, a small linear
    program). It plays the equilibrium mix, so when baiting is right some of the time, it baits
    some of the time.
  • A shield decision is made without knowing which move is coming, as you make it: the moves you
    could have thrown, by your counted energy, against shielding or not, solved the same way. The
    move the engine passes in is ignored.
  • In the play-outs, both sides shield the same way, as if the hardest-hitting move the thrower
    could afford were coming (`_Blind`), so a bait that could be the big move gets shielded.

What it can't avoid is not knowing your team: your Pokémon and moves you haven't shown yet come
from the belief (the team prior, PvPoke's list for the "-list" version), which only learns from
what you reveal, never from how you play (its one style, "none", says nothing about play).
"""
from __future__ import annotations

import math

from .battle import CHARGED, FAST, SWITCH, WAIT, View
from .gamedata import damage
from .opponent_model import cheap_big
from .planner import Planner, _Catcher, _Farmer, _First, _Holder, take_throw
from .policies import Heuristic, Timed


def _softmax(zs: list[float]) -> list[float]:
    top = max(zs)
    es = [math.exp(z - top) for z in zs]
    total = sum(es)
    return [e / total for e in es]


SHARPEST = 50.0   # above this the logit equilibrium is the minimax one, as near as matters


def solve_logit(M: list[list[float]], lam_row: float, lam_col: float,
                iters: int = 5000, tol: float = 1e-9) -> tuple[list[float], list[float], float]:
    """Quantal response (logit) equilibrium of the zero-sum game M (M[i][j] pays the row player): each
    player picks each option with probability proportional to exp(λ × its value to them), against the
    other's mix. λ is how sharp a player is: 0 picks at random, and as λ grows the mixes approach the
    minimax equilibrium; past SHARPEST it is solved as that (solve_game). Returns (x, y, value): the
    row's mix, the column's, and x·M·y.

    The row's mix is the maximum of a concave function, F(x) = H(x)/λr − (1/λc)·log Σ_j exp(−λc·(Mᵀx)_j)
    (its value against the column's logit answer, plus its own entropy), and the maximum is where
    x = softmax(λr·M·y) with y = softmax(−λc·Mᵀx). It climbs F by steps of log x toward λr·M·y,
    halving the step whenever F wouldn't go up."""
    n, m = len(M), len(M[0])
    if max(lam_row, lam_col) > SHARPEST:
        return solve_game(M)

    def col(x):
        if lam_col == 0:
            return [1.0 / m] * m
        return _softmax([-lam_col * sum(M[i][j] * x[i] for i in range(n)) for j in range(m)])

    def value(x, y):
        return sum(x[i] * M[i][j] * y[j] for i in range(n) for j in range(m))

    if lam_row == 0:
        x = [1.0 / n] * n
        y = col(x)
        return x, y, value(x, y)

    def F(x):
        h = -sum(p * math.log(p) for p in x if p > 0) / lam_row
        if lam_col == 0:
            return h + sum(x[i] * sum(M[i]) / m for i in range(n))
        u = [-lam_col * sum(M[i][j] * x[i] for i in range(n)) for j in range(m)]
        top = max(u)
        return h - (top + math.log(sum(math.exp(v - top) for v in u))) / lam_col

    z = [0.0] * n
    x = _softmax(z)
    f, step = F(x), 1.0
    for _ in range(iters):
        y = col(x)
        target = [lam_row * sum(M[i][j] * y[j] for j in range(m)) for i in range(n)]
        if max(abs(a - b) for a, b in zip(x, _softmax(target))) < tol:
            break
        while step > 1e-12:
            nz = [a + step * (b - a) for a, b in zip(z, target)]
            nx = _softmax(nz)
            nf = F(nx)
            if nf >= f - 1e-15:
                z, x, f, step = nz, nx, nf, min(1.0, step * 2)
                break
            step *= 0.5
        else:
            break
    y = col(x)
    return x, y, value(x, y)


def solve_game(M: list[list[float]]) -> tuple[list[float], list[float], float]:
    """Equilibrium (x, y, value) of the zero-sum game M (M[i][j] pays the row player): the row
    player's mix x, the column player's mix y, and the value, by the simplex method on the column
    player's linear program (Bland's rule, so it can't cycle)."""
    n, m = len(M), len(M[0])
    shift = 1.0 - min(min(row) for row in M)   # every entry ≥ 1, so the value is positive
    # Column player: maximize Σw subject to (M + shift) w ≤ 1, w ≥ 0; then y = w / Σw.
    T = [[M[i][j] + shift for j in range(m)] + [float(k == i) for k in range(n)] + [1.0] for i in range(n)]
    obj = [-1.0] * m + [0.0] * n + [0.0]
    basis = [m + i for i in range(n)]
    eps = 1e-12
    while True:
        enter = next((j for j in range(m + n) if obj[j] < -eps), None)
        if enter is None:
            break
        leave = None
        for i in range(n):
            if T[i][enter] > eps:
                ratio = T[i][-1] / T[i][enter]
                if leave is None or ratio < leave[0] - eps or (abs(ratio - leave[0]) <= eps and basis[i] < basis[leave[1]]):
                    leave = (ratio, i)
        r = leave[1]
        pivot = T[r][enter]
        T[r] = [v / pivot for v in T[r]]
        for i in range(n):
            if i != r and T[i][enter]:
                f = T[i][enter]
                T[i] = [a - f * b for a, b in zip(T[i], T[r])]
        f = obj[enter]
        obj = [a - f * b for a, b in zip(obj, T[r])]
        basis[r] = enter
    w = [0.0] * m
    for i, b in enumerate(basis):
        if b < m:
            w[b] = T[i][-1]
    total = sum(w)
    y = [v / total for v in w]
    x = [max(0.0, obj[m + i]) / total for i in range(n)]   # the duals: the row player's mix
    sx = sum(x) or 1.0
    return [v / sx for v in x], y, 1.0 / total - shift


def _mean(samples: list[list[list[float]]]) -> list[list[float]]:
    n = len(samples)
    return [[sum(s[i][j] for s in samples) / n for j in range(len(samples[0][0]))] for i in range(len(samples[0]))]


class _Blind:
    """Shields without knowing which move is coming: as if the hardest-hitting move the thrower
    could afford (by its energy before the throw) were coming. Acts and replaces as `base` does."""

    def __init__(self, base):
        self.base = base

    def act(self, view):
        return self.base.act(view)

    def replace(self, view):
        return self.base.replace(view)

    def shield(self, view, move):
        foe, mine = view._b.sides[1 - view.side].mon, view.mon
        before = foe.energy + move.energy
        options = [c for c in foe.charged if c.energy <= before] or [move]
        worst = max(options, key=lambda c: damage(c, foe.species, mine.species, foe.atk_stage, mine.def_stage))
        return self.base.shield(view, worst)


def default_policy(battle, side: int, seed: int, eps: float = 0.0):
    """What both sides play after the decision being solved: credible baits, throw timing, catching,
    farming down, holding a knockout for extra farm, and shielding blind to which move is coming;
    with `eps`, a random choice that often."""
    base = _Catcher(Timed(Heuristic("baiter", eps=eps, seed=seed)), battle, side, "baiter")
    return _Blind(_Farmer(_Holder(base, battle, side), battle, side))


class Equilibrium(Planner):
    """Plays each decision as a game against an opponent who plays their best (see the module).
    `rollouts` is the number of play-outs per pair of choices."""

    def __init__(self, gd, prior, rollouts: int = 12, seed: int | None = None, name: str = "equilibrium",
                 play_eps: float = 0.1, anchor: float | None = None, informed_shield: bool = False,
                 lam: float | None = None, lam_self: float = 30.0, play_eps_self: float | None = None, **kw):
        """`play_eps`: how often the play-outs choose at random, for both sides. `anchor`: keep the
        default policy's action unless the equilibrium beats it by that many standard errors.
        `informed_shield` (a diagnostic, not fair play): shield knowing which move is coming.
        `lam`: how sharp it takes you to be. None: you always play your best (the minimax game). A
        number: quantal response, where you pick each option with probability proportional to
        exp(lam × its value to you), judged in the situation at hand, so a better option is likelier
        and a close call is close to a coin flip (solve_logit). `lam_self` is its own sharpness there.
        `play_eps_self`: how often its own side in the play-outs chooses at random, if not play_eps.
        `endgame=True` (a Planner option) plays one Pokémon each by the exact 1v1 solution, here too."""
        super().__init__(gd, prior, rollouts=rollouts, styles=("none",), seed=seed, name=name, **kw)
        self.play_eps, self.anchor, self.informed_shield = play_eps, anchor, informed_shield
        self.lam, self.lam_self = lam, lam_self
        self.play_eps_self = play_eps if play_eps_self is None else play_eps_self

    def _solve(self, M):
        return solve_game(M) if self.lam is None else solve_logit(M, self.lam_self, self.lam)
        self.last_value: float | None = None   # the value of the last game it solved, for checking

    # Building and solving the games ------------------------------------------------------------

    def _controllers(self, b, seed: int, mine_first=None, theirs_first=None):
        me, foe = self.side, 1 - self.side
        mine, theirs = default_policy(b, me, seed, self.play_eps_self), default_policy(b, foe, seed + 1, self.play_eps)
        if mine_first is not None:
            mine = _First(mine_first, mine)
        if theirs_first is not None:
            theirs = _First(theirs_first, theirs)
        return [mine, theirs] if me == 0 else [theirs, mine]

    def _their_action(self, b, label: str):
        """One of your options, as it plays out in a sampled battle (where your moves are known)."""
        side = b.sides[1 - self.side]
        mon = side.mon
        if label in ("cheap", "big"):
            order = cheap_big(mon)
            i = (0 if label == "cheap" else None) if order is None else order[0 if label == "cheap" else 1]
            return CHARGED(i) if i is not None and mon.energy >= mon.charged[i].energy else FAST
        if label.startswith("switch"):
            bench, k = side.bench(), int(label[-1])
            return SWITCH(bench[k]) if not side.switch_timer and k < len(bench) else FAST
        return FAST

    def _their_costs(self, view: View) -> list[int]:
        sid = view.foe_species.id
        return sorted(self.gd.moves[m].energy for m, w in self.belief.moves_posterior(sid) if w > 0 and m in self.gd.moves)

    def _their_options(self, view: View) -> list:
        if view.foe_timer[0] > 0:
            return [None]   # mid fast move: nothing for them to choose this turn
        energy = self.belief.counter.energy.get(view.foe_species.id, 0)
        costs = self._their_costs(view)
        labels = ["fast"]
        if costs and energy >= costs[0]:
            labels.append("cheap")
        if len(costs) > 1 and energy >= costs[1]:
            labels.append("big")
        can_switch = self.belief.counter.switch_ready <= view.turn and view.foe_remaining > 1
        if can_switch and (self.key_moment(view) or self._i_can_throw(view)):
            labels += [f"switch{k}" for k in range(view.foe_remaining - 1)]
        return labels

    def _i_can_throw(self, view: View) -> bool:
        return any(view.mon.energy >= c.energy for c in view.mon.charged)

    def _my_options(self, view: View) -> list:
        legal = view.legal_actions()
        rows = [a for a in legal if a[0] in ("fast", "charged")]
        energy = self.belief.counter.energy.get(view.foe_species.id, 0)
        costs = self._their_costs(view)
        they_can_throw = bool(costs) and energy >= costs[0]
        if view.can_switch and (self.key_moment(view) or they_can_throw):
            rows += [a for a in legal if a[0] == "switch"] + [WAIT]
        return rows

    def _samples(self, view: View, rows: list, cols: list) -> list[list[list[float]]]:
        """Each play-out's value for every pair of choices, on common sampled teams and seeds."""
        out = []
        for _ in range(self.rollouts):
            p = self.belief.sample(self.rng)
            seed = self.rng.randrange(1 << 30)
            root = self.belief.determinize(view, p)
            one = [[0.0] * len(cols) for _ in rows]
            for i, a in enumerate(rows):
                for j, c in enumerate(cols):
                    b = root.clone(seed)
                    theirs = None if c is None else self._their_action(b, c)
                    b.play(self._controllers(b, seed, a, theirs))
                    one[i][j] = self._value(b)
            out.append(one)
        return out

    def _matrix(self, view: View, rows: list, cols: list) -> list[list[float]]:
        return _mean(self._samples(view, rows, cols))

    def _pick(self, mix: list[float]) -> int:
        return self.rng.choices(range(len(mix)), mix)[0]

    # Decisions ----------------------------------------------------------------------------------

    def _their_pause_options(self, view: View) -> list:
        """Yours in the pause after a charged move: stay ("fast", which stays there), or switch, if
        your counted timer has run out and your Pokémon didn't just come in after a faint."""
        labels = ["fast"]
        if (self.belief.counter.switch_ready <= view.turn and view.foe_remaining > 1
                and view.foe_entered < view.turn - 1):
            labels += [f"switch{k}" for k in range(view.foe_remaining - 1)]
        return labels

    def act(self, view: View):
        self.belief.see(view)
        if view.pause:   # a free switch or not, against yours, both at once
            if not self.key_moment(view):
                return WAIT
            rows, cols = view.legal_actions(), self._their_pause_options(view)
        else:
            if self.endgame and not self.oracle:
                dp = self.endgame.player(view, self.belief)
                if dp is not None:
                    return dp.act(view)
            if self.holds(view):
                return FAST   # holding the knockout is never worse: they can't throw first or get away
            rows = self._my_options(view)
            if len(rows) == 1:
                return rows[0]
            cols = self._their_options(view)
        samples = self._samples(view, rows, cols)
        x, y, v = self._solve(_mean(samples))
        self.last_value = v
        if self.anchor is not None:
            default = self.default.act(view)
            if default in rows:   # keep it unless the equilibrium is clearly better, against their best reply
                d = rows.index(default)
                diffs = [sum(x[i] * y[j] * s[i][j] for i in range(len(rows)) for j in range(len(cols)))
                         - sum(y[j] * s[d][j] for j in range(len(cols))) for s in samples]
                mean = sum(diffs) / len(diffs)
                se = (sum((t - mean) ** 2 for t in diffs) / max(len(diffs) - 1, 1) / len(diffs)) ** 0.5
                if not mean > self.anchor * se:
                    return default
        return rows[self._pick(x)]

    def shield(self, view: View, move) -> bool:
        """Whether to shield, not knowing which move is coming (`move` is ignored): the moves you
        could have thrown, by your counted energy, against shielding or not."""
        if view.me.shields == 0 or view.mon.form == "disguised":
            return False
        self.belief.see(view)
        if self.endgame and not self.oracle:
            dp = self.endgame.player(view, self.belief, incoming=move)
            if dp is not None:
                return dp.shield(view, move)
        sid, foe = view.foe_species.id, 1 - self.side
        energy = self.belief.counter.energy.get(sid, 0)
        sums, counts = [[0.0, 0.0], [0.0, 0.0]], [0, 0]
        for _ in range(self.rollouts):
            p = self.belief.sample(self.rng)
            seed = self.rng.randrange(1 << 30)
            if sid not in p.moves:
                continue
            moves = sorted((self.gd.moves[c] for c in p.moves[sid][1] if c in self.gd.moves), key=lambda c: c.energy)
            if self.informed_shield:   # the diagnostic: as if it knew which move was coming
                moves = [move]
            for j, m in enumerate((moves[0], moves[-1]) if moves else ()):
                if m.energy > energy:
                    continue   # they couldn't have thrown that one
                root = self.belief.determinize(view, p, incoming=m)
                for i, shield in enumerate((False, True)):
                    b = root.clone(seed)
                    ctrls = self._controllers(b, seed)
                    take_throw(b, self.side, m, shield, ctrls, view.queued_after)
                    b.play(ctrls)
                    sums[i][j] += self._value(b)
                counts[j] += 1
        cols = [j for j in (0, 1) if counts[j]]
        if not cols:   # no sampled moveset fits the count: shield below half HP
            return view.mon.hp < 0.5 * view.mon.max_hp
        M = [[sums[i][j] / counts[j] for j in cols] for i in (0, 1)]
        x, _, v = self._solve(M)
        self.last_value = v
        return self.rng.random() < x[1]

    def replace(self, view: View) -> int:
        bench = view.me.bench()
        if len(bench) == 1:
            return bench[0]
        self.belief.see(view)
        totals = [0.0] * len(bench)
        for _ in range(self.rollouts):
            p = self.belief.sample(self.rng)
            seed = self.rng.randrange(1 << 30)
            root = self.belief.determinize(view, p)
            for k, i in enumerate(bench):
                b = root.clone(seed)
                ctrls = self._controllers(b, seed)
                b.finish_replace(self.side, i, ctrls)
                b.play(ctrls)
                totals[k] += self._value(b)
        return bench[max(range(len(bench)), key=totals.__getitem__)]
