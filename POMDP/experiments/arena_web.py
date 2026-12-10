"""The arena, run by a browser instead of a server: no threads, and only our bot, `pomcp-list-both-all:z_switch=2`
or its real-time version `pomcp-rt`.

`arena.Game` plays a battle in its own thread, and the engine asks it for your choices in the
middle of a turn (an action, a shield when they throw, a pick after a faint), so it waits there for
your press. A browser running Python (Pyodide) has no threads to wait in. So `WebGame` plays each
turn on a copy of the battle, and when the engine asks you something you haven't answered yet, it
drops that copy, shows the question, and plays the turn again from the start once you answer, with
your answers so far filled in. The bot's choices in the dropped copy are kept and given again
(`_Memo`), so it never thinks twice about the same decision, and the replay matches exactly: the
battle's random draws restart from the same state. The page sees the same `state()` as from the
server, and `tick()`, called every few milliseconds, moves the battle on.

In real time, `pomcp-rt` thinks in the wait before each turn (realtime.RealTime.ponder), a slice per
tick, so the page still answers while it thinks.

Everything else is the arena's: the page, its prompts, turn by turn and real time, the coach, and
your record, which the browser keeps (the page hands its saved games to `setup`). Your own recorded
teams aren't in the web version's data, so only PvPoke's top teams and teams you build are offered.

    PYTHONPATH=. python3 -m experiments.arena_web     # plays a battle with scripted presses, as a check
"""
from __future__ import annotations

import json
import random
import time
import traceback
from pathlib import Path

from experiments.arena import (CHARGE_PAUSE, COUNTDOWN, FAINT_PAUSE, OPPONENTS, TURN_SECONDS, Arena, Game, Quit,
                               team_by_label)
from experiments.top_teams import FORMAT, label
from mango_pomdp import gamedata
from mango_pomdp.battle import FAST, WAIT, Battle, View
from mango_pomdp.team_prior import TeamPrior, build_team

# The bot of the author's human evaluation: two trees, switches only at 2 standard errors.
OPPONENT = "pomcp-list-both-all:z_switch=2"
WEB_OPPONENTS = (OPPONENT, "pomcp-rt")   # and the same bot for real time
PONDER_SLICE = 0.03   # seconds the real-time bot thinks per tick, so the page's calls wait no longer


class NeedInput(Exception):
    """The engine asked you something you haven't answered yet: the turn is played again once you have."""


def copy_battle(b: Battle) -> Battle:
    """Everything a turn changes, random state and log included, so a turn can be played again."""
    c = b.clone()
    c.rng.setstate(b.rng.getstate())
    c.log = list(b.log) if b.log is not None else None
    c.tie = dict(b.tie) if b.tie else None
    return c


class _Memo:
    """The bot, answering a turn played again from what it chose the first time."""

    def __init__(self, bot):
        self.bot, self.calls, self.k = bot, [], 0

    def __getattr__(self, name):
        return getattr(self.bot, name)

    def _ask(self, kind: str, f, *args):
        if self.k < len(self.calls):
            done, value = self.calls[self.k]
            if done != kind:
                raise RuntimeError(f"a turn played again asked the bot for {kind}, not {done}")
        else:
            value = f(*args)
            self.calls.append((kind, value))
        self.k += 1
        return value

    def act(self, view):
        return self._ask("act", self.bot.act, view)

    def shield(self, view, move):
        return self._ask("shield", self.bot.shield, view, move)

    def replace(self, view):
        return self._ask("replace", self.bot.replace, view)


class WebGame(Game):
    """`arena.Game` without its thread: `tick()` moves it on, and a choice you haven't made yet
    stops the turn until `press()` brings it (see the module docstring)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.memo = _Memo(self.foe)
        self.committed: Battle | None = None   # the battle as of the last finished turn
        self.answers: list = []                # your answers this turn, in the order the engine asked
        self.k = 0                             # how many of them this play of the turn has used
        self.asking: tuple | None = None       # (kind, legal actions, in the pause) while it waits for you
        self.stage = "init"
        self.due = 0.0                         # monotonic time the next step may happen (paced stages)
        self.last = time.monotonic()           # last tick, to hold time still while paused
        self.mark, self.pause_secs = 0.0, 0.0
        self.observers: list = []
        self.trace: list | None = None   # a list to log each finished turn's answers and the bot's (tests)

    def start_thread(self):   # nothing to start: the page's ticks move the battle on
        return None

    # Moving on ----------------------------------------------------------------------------------

    def tick(self) -> None:
        now = time.monotonic()
        held, self.last = (now - self.last) if self.paused else 0.0, now
        self.due += held   # paused time doesn't count
        self.mark += held
        if self.asking and self.prompt and self.prompt.get("left") is not None and not self.paused:
            self.prompt["left"] -= now - getattr(self, "_prompt_tick", now)
        self._prompt_tick = now
        try:
            if self.stage in ("over", "error"):
                return
            if self.stopped:
                raise Quit
            if self.stage == "init":
                return self._init()
            if self.stage == "countdown":
                self._ponder(self.due - now)
                if time.monotonic() >= self.due:
                    with self.cv:
                        self.phase = "play"
                        self.seq += 1
                    self.stage = "turn"
                return
            if self.stage == "turn":
                return self._turn()
            if self.stage == "wait":
                if (self.waiting_next and self.next_pressed) or (not self.waiting_next and now >= self.due):
                    with self.cv:
                        self.waiting_next = False
                        self.seq += 1
                    self.stage = "step"
                return
            if self.stage == "input":
                return self._input_arrived()
            if self.stage == "step":
                if self.mode == "realtime" and now < self.due:
                    self._ponder(self.due - now)
                    return
                return self._step()
        except Quit:
            self.stage = "over"
            if self.forfeited and self.committed is not None:
                self.battle = self.committed
                self.asking, self.prompt = None, None
                self._finish(self.committed, forfeit=True)
                return
            with self.cv:
                self.phase, self.prompt = "quit", None
                self.seq += 1
        except Exception:
            self.stage = "error"
            with self.cv:
                self.phase, self.error = "error", traceback.format_exc()
                self.seq += 1

    def _ponder(self, left: float) -> None:
        """Real time: a slice of the wait for a bot that thinks ahead (realtime.RealTime)."""
        ponder = getattr(self.foe, "ponder", None)
        if ponder is not None and self.pace and not self.paused and left > 0.005:
            ponder(View(self.committed, 1), min(left, PONDER_SLICE))

    def _init(self) -> None:
        gd = self.gd
        b = Battle([build_team(gd, self.ours), build_team(gd, list(gd.teams[self.theirs].spec))], seed=self.seed)
        self.committed = self.battle = b
        if hasattr(self.foe, "start"):
            self.foe.start(1)
        if self.coach:
            self.coach.start(0)
        self.observers = [o for o in (self, self.foe, self.coach) if o is not None and hasattr(o, "observe")]
        for o in self.observers:
            o.observe(b.log)
        self._publish()
        if self.mode == "realtime":
            self.stage, self.due = "countdown", time.monotonic() + (COUNTDOWN if self.pace else 0.0)
        else:
            with self.cv:
                self.phase = "play"
                self.seq += 1
            self.stage = "turn"

    def _turn(self) -> None:
        """The start of a turn, as in arena.Game._run: before_turn, the coach, and in turn by turn a
        locked turn shown for a moment (or until Next)."""
        b = self.committed
        pausing = bool(b.pause)
        for o in self.observers:
            if hasattr(o, "before_turn") and not pausing:
                o.before_turn(View(b, o.side))
        free = b.sides[0].busy_until <= b.turn and (not pausing or 0 in b.pause)
        hint = self._describe(b.view(0), self.coach.act(b.view(0))) if self.coach and free else None
        with self.cv:
            self.hint = hint
        self._publish()
        if self.mode == "realtime":
            self.stage, self.due = "step", self.mark + (self.pause_secs if self.pace else 0.0)
        elif not free and not pausing:
            if self.step_secs is None:
                with self.cv:
                    self.waiting_next, self.next_pressed = True, False
                    self.seq += 1
            else:
                self.due = time.monotonic() + self.step_secs
            self.stage = "wait"
        else:
            self.stage = "step"

    def _step(self) -> None:
        """Plays the turn on a copy of the battle. If it needs a choice of yours not made yet, the copy
        is dropped and the turn waits for it (stage "input"); else the copy is the battle."""
        work = copy_battle(self.committed)
        start = len(work.log)
        self.battle, self.k, self.memo.k = work, 0, 0
        try:
            work.step([self, self.memo])
        except NeedInput:
            self.battle = self.committed
            self.stage = "input"
            return
        self.committed = work
        if self.trace is not None:
            self.trace.append((list(self.answers), [v for _, v in self.memo.calls]))
        self.answers.clear()
        self.memo.calls.clear()
        new = work.log[start:]
        for o in self.observers:
            o.observe(new)
        self._publish()
        if work.done:
            self.stage = "over"
            self._finish(work)
            return
        self.mark = time.monotonic()
        pausing = bool(work.pause)
        self.pause_secs = TURN_SECONDS / self.speed if new or not pausing else 0.0
        if any(e.kind == "charged" for e in new):
            self.pause_secs += CHARGE_PAUSE
        if any(e.kind == "faint" for e in new):
            self.pause_secs += FAINT_PAUSE
        self.stage = "turn"

    def _input_arrived(self) -> None:
        """While it waits for you: an action you pressed, a shield or pick answered, or the prompt's
        time run out (real time). Then the turn is played again with it."""
        kind, legal, pause, default = self.asking
        answer = None
        with self.cv:
            if kind == "act":
                choice, self.intent = self.intent, None
                if choice in legal:
                    answer = choice
                elif pause and choice is not None:
                    answer = WAIT   # in the pause, a fast or charged move means stay in
            elif self.answer is not None:
                answer, self.answer = self.answer, None
            elif self.prompt is not None and self.prompt.get("left") is not None and self.prompt["left"] <= 0:
                answer = default   # real time: the prompt timed out
            if answer is None:
                return
            if kind == "act":
                self.choosing = False
            self.prompt, self.asking = None, None
            self.seq += 1
        self.answers.append(answer)
        self.stage = "step"
        self._step()

    # The controller for side 0: answers given this turn, else ask -------------------------------

    def _given(self):
        if self.k < len(self.answers):
            self.k += 1
            return True, self.answers[self.k - 1]
        return False, None

    def act(self, view: View):
        done, answer = self._given()
        if done:
            return answer
        if self.mode == "realtime":   # never waits: what you pressed since the last turn
            answer = super().act(view)
            self.answers.append(answer)
            self.k += 1
            return answer
        legal = view.legal_actions()
        snap = self._snap(view)
        with self.cv:
            self.snap = snap
            self.intent, self.choosing = None, True
            self.asks += 1
            self.asking = ("act", legal, bool(view.pause), None)
            self.seq += 1
        raise NeedInput

    def shield(self, view: View, move) -> bool:
        if view.mon.form == "disguised":
            return False   # Mimikyu's Disguise takes it for free
        done, answer = self._given()
        if done:
            return bool(answer)
        self._ask_prompt(self._shield_prompt(view, move), self.shield_secs, False, view)

    def replace(self, view: View) -> int:
        bench = view.me.bench()
        if len(bench) == 1:
            return bench[0]
        done, answer = self._given()
        if done:
            return answer if answer in bench else bench[0]
        prompt = {"kind": "replace", "fainted": view.mon.species.name,
                  "options": [{"i": i, "name": view.me.mons[i].species.name, "hp": view.me.mons[i].hp,
                               "max": view.me.mons[i].max_hp} for i in bench]}
        if self.coach:
            pick = self.coach.replace(view)
            prompt["hint"] = view.me.mons[pick].species.name if pick in bench else None
        self._ask_prompt(prompt, self.replace_secs, bench[0], view)

    def _ask_prompt(self, prompt: dict, secs: float | None, default, view: View):
        snap = self._snap(view)
        with self.cv:
            self.snap = snap
            self.answer = None
            self.prompt = dict(prompt, left=secs)
            self.asking = (prompt["kind"], None, False, default)
            self.seq += 1
        self._prompt_tick = time.monotonic()
        raise NeedInput


class WebArena(Arena):
    """The arena's setup, new game, state and presses, for the browser: one opponent, and the record
    from the games the browser saved (`setup(rows)`), written where `record` reads them."""

    game_class = WebGame

    def __init__(self, log: Path):
        gd = gamedata.use(FORMAT)
        super().__init__(gd, TeamPrior(gd, top_n=len(gd.ranked)), log=log, battles=None)

    def setup(self, rows: list[dict] | None = None) -> dict:
        if rows is not None:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            self.log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        out = super().setup()
        out["mine"] = out["faced"] = []   # your recorded teams stay off the web
        out["opponents"] = [{"value": k, "text": OPPONENTS[k]} for k in WEB_OPPONENTS]
        out["bots"] = [r for r in out["bots"] if r["opponent"] in WEB_OPPONENTS]
        out["record"] = [r for r in out["record"] if r["opponent"] in WEB_OPPONENTS]
        return out

    def new(self, msg: dict) -> None:
        gd, pvpoke = self.gd, self.gd.team_pool("pvpoke")
        you, them = msg.get("you") or label(gd, pvpoke[0]), msg.get("them") or "random-pvpoke"
        for team in (you, them):
            if team not in ("own", "random-pvpoke") and team_by_label(gd, team) not in pvpoke:
                raise ValueError(f"{team!r} isn't one of PvPoke's top teams")
        opponent = msg.get("opponent") if msg.get("opponent") in WEB_OPPONENTS else OPPONENT
        super().new(dict(msg, you=you, them=them, opponent=opponent))

    def tick(self) -> None:
        with self.lock:
            game = self.game
        if game:
            game.tick()

    def rows(self) -> list[dict]:
        """Every game in the record, for the browser to save."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]


# A check: battles with scripted presses ---------------------------------------------------------

def play_scripted(arena: WebArena, msg: dict, seed: int = 0, max_secs: float = 600.0, trace: bool = False) -> dict:
    """Starts a game and answers everything at random (legal actions, shields, picks), ticking the
    game the way the page does, until it ends. Returns the final state. With `trace`, the game logs
    every finished turn's answers (WebGame.trace)."""
    rng = random.Random(seed)
    arena.new(msg)
    game = arena.game
    game.step_secs = 0.0 if game.step_secs is not None else None
    game.pace = False   # no waiting between turns
    if trace:
        game.trace = []
    end = time.monotonic() + max_secs
    while time.monotonic() < end:
        arena.tick()
        s = arena.state()
        if s["phase"] in ("over", "error", "quit"):
            return s
        if s.get("waiting_next"):
            arena.press({"do": "next"})
        if s.get("prompt"):
            p = s["prompt"]
            if p["kind"] == "shield":
                arena.press({"do": "shield", "on": rng.random() < 0.5})
            else:
                arena.press({"do": "replace", "i": rng.choice(p["options"])["i"]})
        elif s.get("choosing") and game.asking:
            legal = game.asking[1]
            kind, i = rng.choice(legal)
            arena.press({"do": kind, **({"i": i} if kind in ("charged", "switch") else {})})
        elif game.mode == "realtime":
            arena.press({"do": "fast"})
    raise TimeoutError("the scripted battle didn't finish")


def main():
    import tempfile
    log = Path(tempfile.mkdtemp()) / "games.jsonl"
    arena = WebArena(log)
    setup = arena.setup([])
    for mode, rollouts in (("turns", 12), ("realtime", 4)):
        t = time.monotonic()
        s = play_scripted(arena, {"you": setup["pvpoke"][0]["value"], "them": "random-pvpoke", "mode": mode,
                                  "rollouts": rollouts, "speed": 2.0, "coach": mode == "turns"})
        print(f"{mode}: {s['phase']} on turn {s.get('turn')}, {s['result']['text'] if s.get('result') else s.get('error')}"
              f" ({time.monotonic() - t:.0f}s, bot decisions {arena.game.foe.decisions})")
    print("record:", arena.setup()["bots"])


if __name__ == "__main__":
    main()
