"""A battle simulator in your browser: you against the planner, turn by turn or in real time.

    cd POMDP
    python3 -m experiments.arena              # opens http://127.0.0.1:8228
    python3 -m experiments.arena --phone      # also serves it on your Wi-Fi, to play on your phone
    python3 -m experiments.arena --record     # your record against each bot, from your games here

The battle runs here, in the same engine the planner plans with. The page only ever gets what your
screen would show (their bench stays hidden until it comes in), plus, if you leave it on, their
energy counted from their moves the way ManGo counts it and the damage numbers.

Turn by turn (the default), the game waits for your action on every turn you're free: a fast move,
a charged move you can afford, a switch, or waiting a turn. A fast move takes its full length: pick
a 5-turn move and the next 4 turns play out without you, as in the game, unless a charged move
interrupts it. Shield prompts and picks after a faint wait for you.

In real time, a turn goes by every half second, with a pause after each charged move, a shield
prompt that waits for your answer, and a pick after a faint with a time limit. Fast moves go by
themselves (auto attack, always on); charged moves fire when your fast move finishes.

Either way, after every charged move (yours or theirs, shielded or not) the game pauses, and
either of you can switch then for free: the Pokémon coming in plays the next turn, and you both
pick that turn's move seeing who's in. Not when a Pokémon fainted that turn: then the next turn
starts with its replacement in. Turn by turn, the pause asks you: a bench Pokémon, or stay.
In real time, press a switch during the charged move's pause. Any other switch costs a turn.

Opponents are players from mango_pomdp.match. "blind" picks the rollout planner or POMCP at random
and tells you which only at the end. Finished games go to data/local/arena/games.jsonl, and each
whole battle to data/local/arena/battles/ (both git-ignored): the teams, the seed and every decision
both sides made, enough to replay it exactly (`replay`). `python3 -m experiments.opponent_model
--arena` adds your decisions in them to what the planner's learned opponent is fitted on.

With --phone, anyone on your Wi-Fi can open the page while it runs. Ctrl+C stops it.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import socket
import threading
import time
import traceback
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mango_pomdp import gamedata
from mango_pomdp.battle import FAST, MAX_ENERGY, TIME_LIMIT_TURNS, WAIT, Battle, View
from mango_pomdp.belief import EnergyCounter
from mango_pomdp.gamedata import damage
from mango_pomdp.match import make_player
from mango_pomdp.policies import STYLES
from mango_pomdp.team_prior import TeamPrior, build_team
from mango_pomdp.timeline import render
from experiments.top_teams import FORMAT, label, rotate, short, team_index

PAGE = Path(__file__).with_name("arena.html")
LOG = Path(__file__).resolve().parents[1] / "data" / "local" / "arena" / "games.jsonl"
BATTLES = LOG.parent / "battles"   # one JSON file per finished battle, replayable
# The battle rules a saved battle was played under; replays and training need the same rules.
# Bump it whenever the rules change: the arena then deletes the saved battles and record lines
# from earlier rules when it starts (purge_old_rules), so everything starts over.
#   7 (2026-12-10): PvPoke's game data of 2026-12-09, with its 2026-12-06 rebalance of 8 moves
#   6 (2026-12-02): CMP goes by the Attack stat without a shadow's bonus or buffs (it counted both)
#   5 (2026-12-01): no free switch after a turn where a Pokémon fainted
#   4 (2026-12-01): a free switch in the pause after every charged move, both sides choosing at
#                   once; any other switch costs a turn (the free switch used to be the turn after)
#   3 (2026-11-30): every charged move also takes 10 s off both switch timers
#   2 (2026-11-30): a charged move goes before fast moves in progress, which land right after it
#   1: fast moves in progress landed first
RULES = 7
# The bots' version. Bump it when the bots change enough that your record against them should start
# over: the arena then clears the record lines from earlier versions when it starts. The saved
# battles stay, since they hold both sides' decisions and still replay the same.
#   2 (2026-12-01): every bot decides shields blind, as you do: not knowing which move is coming
#   1 (2026-11-30): the bots hold a knockout for extra farm when they can still throw first (CMP)
BOTS = 2
TURN_SECONDS = 0.5
# The chance the bots give your team being one of PvPoke's top teams: of the 63 teams in your recorded
# battles, 1 is exactly one and 9 share two Pokémon with one. The rest of the time it's any team.
LISTED_SHARE = 0.15
CHARGE_PAUSE = 1.5    # seconds the game stops for a charged move (the minigame and animation, roughly)
FAINT_PAUSE = 1.0
COUNTDOWN = 3.0
BLIND = ("planner-list-mixed", "pomcp-list-mixed")
OPPONENTS = {
    "planner-list": "Rollout planner that knows PvPoke's top teams",
    "planner-list-mirror": "Rollout planner that assumes you play like it does; 1v1 endgames played exactly",
    "planner-list-mirror-20": "The same, but not sure of your exact reply (20% random): you play well by the situation, no type",
    "pomcp-list-both": "Search tree over its decisions and your charged-move ones (throws, shields blind): no guess at how you play",
    "pomcp-list-both-all": "The same, and your switches and picks after a faint are in its search too",
    "pomcp-list-both-all:z_switch=2": "The same, but it switches only when its rollouts clearly favor it "
                                      "(2 standard errors, not 1): fewer switches into a bad matchup",
    "pomcp-rt": "The same bot for real time: it thinks while the battle waits, never holding up a turn "
                "(turn by turn it plays as the one above)",
    "equilibrium-list": "Each turn solved as a game against your best reply; no guess at how you play; shields blind",
    "planner-list-mixed": "Rollout planner, top teams, weighs five opponent styles",
    "pomcp-list-mixed": "POMCP: the same, with a search tree over its later decisions",
    "blind": "Rollout planner or POMCP at random, revealed at the end",
    "planner": "Rollout planner with only the general team prior",
    **{s: f"Heuristic: {s}" for s in STYLES},
}


class Quit(Exception):
    pass


class Recorder:
    """Passes a controller's decisions through and writes each one down, in the order the engine
    asked for them, so the battle can be replayed exactly (see `replay`)."""

    def __init__(self, inner, side: int, out: list):
        self.inner, self.side, self.out = inner, side, out

    def act(self, view):
        a = self.inner.act(view)
        self.out.append({"side": self.side, "turn": view.turn, "kind": "act", "choice": list(a)})
        return a

    def shield(self, view, move) -> bool:
        x = bool(self.inner.shield(view, move))
        self.out.append({"side": self.side, "turn": view.turn, "kind": "shield", "choice": x})
        return x

    def replace(self, view) -> int:
        i = self.inner.replace(view)
        self.out.append({"side": self.side, "turn": view.turn, "kind": "replace", "choice": i})
        return i


class _Scripted:
    """Plays back one side's recorded decisions, telling `hook` about each one as it's made."""

    def __init__(self, side: int, decisions: list[dict], hook=None):
        self.side, self.hook, self.b = side, hook, None
        self.queue = {k: deque(d["choice"] for d in decisions if d["side"] == side and d["kind"] == k)
                      for k in ("act", "shield", "replace")}

    def act(self, view):
        a = tuple(self.queue["act"].popleft())
        if self.hook:
            self.hook("act", self.b, self.side, a)
        return a

    def shield(self, view, move) -> bool:
        x = self.queue["shield"].popleft()
        if self.hook:
            self.hook("shield", self.b, self.side, x, move)
        return x

    def replace(self, view) -> int:
        i = self.queue["replace"].popleft()
        if self.hook:
            self.hook("replace", self.b, self.side, i)
        return i


def replay(gd, record: dict, hook=None) -> Battle:
    """The battle in an arena record, played again from its seed and both sides' decisions. The
    engine is deterministic given those, so it comes out the same. `hook(kind, battle, side,
    choice[, move])` is called just before each decision takes effect, with the battle as it was.
    A forfeited battle is played up to the last turn that finished before the forfeit. A battle
    saved under other rules (RULES) can't be replayed exactly, so it's refused."""
    if record.get("rules", 1) != RULES:
        raise ValueError(f"{record.get('id', 'that battle')} was played under earlier battle rules "
                         f"({record.get('rules', 1)}, now {RULES}) and doesn't replay the same")
    teams = [[(sid, fast, tuple(charged)) for sid, fast, charged in team] for team in record["teams"]]
    b = Battle([build_team(gd, teams[0]), build_team(gd, teams[1])], seed=record["seed"])
    players = [_Scripted(s, record["decisions"], hook) for s in (0, 1)]
    for p in players:
        p.b = b
    b.play(players, max_turns=record["turns"] if record.get("forfeit") else 10_000)
    return b


def load_battles(folder: Path = BATTLES) -> list[dict]:
    """Every saved arena battle, oldest first, each with an "id" (its file name)."""
    out = []
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        rec = json.loads(path.read_text())
        rec["id"] = path.stem
        out.append(rec)
    return out


def move_info(m) -> dict:
    return {"name": m.name, "type": m.type, "energy": m.energy, "gain": m.energy_gain, "turns": m.turns}


def movepool(gd, sid: str) -> tuple[list[str], list[str]]:
    """The fast and charged moves a species can run (PvPoke's move usage lists)."""
    sp = gd.species[sid]
    return ([m for m, _ in sp.fast_usage if m in gd.moves], [m for m, _ in sp.charged_usage if m in gd.moves])


def custom_spec(gd, spec, moves) -> list[tuple[str, str, tuple[str, ...]]]:
    """A team's species with the moves you picked: [[fast, [charged, charged?]], ...] in team order.
    Each move has to be in that species' movepool, with one or two different charged moves."""
    if not isinstance(moves, list) or len(moves) != len(spec):
        raise ValueError("pick moves for each Pokémon on the team")
    out = []
    for (sid, _, _), pick in zip(spec, moves):
        fast, charged = pick[0], [c for c in pick[1] if c]
        fasts, chargeds = movepool(gd, sid)
        name = gd.species[sid].name
        if fast not in fasts:
            raise ValueError(f"{name} can't run {gd.moves[fast].name if fast in gd.moves else fast}")
        if not 1 <= len(charged) <= 2 or len(set(charged)) < len(charged) or any(c not in chargeds for c in charged):
            raise ValueError(f"{name} needs one or two different charged moves from its movepool")
        out.append((sid, fast, tuple(charged)))
    return out


def twin(gd, sid: str) -> str | None:
    """The same Pokémon's shadow form, or a shadow's regular form, if the game data has it."""
    alt = sid.removesuffix("_shadow") if sid.endswith("_shadow") else sid + "_shadow"
    return alt if alt in gd.species and all(movepool(gd, alt)) else None


def listed_team(gd, spec, team) -> list[tuple[str, str, tuple[str, ...]]]:
    """A listed team with your changes, [[species, fast, [charged...]], ...] in team order: each
    Pokémon as listed or its shadow (or regular) form, with moves from that form's movepool."""
    if not isinstance(team, list) or len(team) != len(spec) or not all(isinstance(t, list) and len(t) == 3 for t in team):
        raise ValueError("pick moves for each Pokémon on the team")
    for (sid, _, _), t in zip(spec, team):
        if t[0] not in (sid, twin(gd, sid)):
            raise ValueError(f"{gd.species[sid].name} can only be swapped for its shadow or regular form")
    return custom_spec(gd, [(t[0], None, ()) for t in team], [[t[1], t[2]] for t in team])


def own_team(gd, team) -> list[tuple[str, str, tuple[str, ...]]]:
    """A team you built: [[species, fast, [charged, charged?]], ...], three different species (by
    Pokédex number, so not a Pokémon and its shadow or regional form), each with moves from its
    movepool."""
    if not isinstance(team, list) or len(team) != 3 or not all(isinstance(t, list) and len(t) == 3 for t in team):
        raise ValueError("a team is three Pokémon, each with a fast move and charged moves")
    if any(t[0] not in gd.species for t in team):
        raise ValueError("unknown Pokémon on the team")
    if len({gd.species[t[0]].dex for t in team}) < 3:
        raise ValueError("a team can't have two of the same species")
    return custom_spec(gd, [(t[0], None, ()) for t in team], [[t[1], t[2]] for t in team])


class Game:
    """One battle in its own thread. It is also the controller for side 0 (you). Turn by turn
    (mode "turns"), `act` waits for your action; in real time ("realtime") it takes what you pressed
    since the last turn. `shield`/`replace` wait for your answer, up to a time limit in real time.
    The engine only asks for an action when your fast move has finished, so a long fast move locks
    you out until then. The page polls `state()` and sends presses to `press()`."""

    side = 0

    def __init__(self, gd, prior, mine: int, theirs: int, lead: int = 1, opponent: str = "planner-list",
                 rollouts: int = 12, mode: str = "turns", step_secs: float | None = 0.4, speed: float = 1.0,
                 shield_secs: float | None = None, replace_secs: float | None = 10.0, coach: bool = False,
                 info: bool = True, seed: int | None = None, log: Path | None = LOG,
                 battles: Path | None = BATTLES, pace: bool = True, spec=None):
        """Turn by turn, `step_secs` is how long each turn you're locked out of is shown (None: until
        you press Next); real time, `speed` scales the half-second turn. `spec` is your team with
        your own moves (custom_spec), in team order; by default the team's listed moves. With
        `mine` None it's a team you built (own_team), and `spec` is required."""
        if mode not in ("turns", "realtime"):
            raise ValueError(f"mode is turns or realtime, not {mode!r}")
        self.mode, self.step_secs = mode, step_secs
        if mode == "turns":
            shield_secs = replace_secs = None   # nothing is timed turn by turn
        self.gd, self.mine, self.theirs, self.lead = gd, mine, theirs, lead
        rng = random.Random(seed)
        self.blind = opponent == "blind"
        self.opponent = rng.choice(BLIND) if self.blind else opponent
        self.rollouts, self.speed, self.info = rollouts, speed, info
        self.shield_secs, self.replace_secs = shield_secs, replace_secs
        self.log_path, self.battles_dir, self.pace = log, battles, pace
        self.decisions: list[dict] = []   # both sides', in order, for the saved battle
        self.seed = rng.randrange(1 << 30)
        if mine is None and not spec:
            raise ValueError("a team you built needs its Pokémon and moves")
        spec = [tuple(m) for m in spec] if spec else list(gd.teams[mine].spec)
        self.spec = spec   # your team in its own order, for the record
        self.custom = mine is None or tuple(spec) != tuple(gd.teams[mine].spec)
        self.you_label = label(gd, mine) if mine is not None else "own"
        self.ours = rotate(spec, lead)
        # The opponent's list prior: PvPoke's top teams, leaving out its own (as in experiments.play).
        listed = [t for k, t in enumerate(gd.teams) if t.source == "pvpoke" and k != theirs]
        self.foe = make_player(self.opponent, gd, prior, rng.randrange(1 << 30), rollouts=rollouts, teams=listed,
                               listed_share=LISTED_SHARE)
        self.coach = make_player("planner-list", gd, prior, rng.randrange(1 << 30), rollouts=rollouts,
                                 teams=[gd.teams[k] for k in gd.team_pool("pvpoke")]) if coach else None
        if mode == "realtime":   # a turn goes by every half second: no planner may think longer than one
            for bot in (self.foe, self.coach):
                if hasattr(bot, "time_limit") and not bot.time_limit:
                    bot.time_limit = TURN_SECONDS
        elif hasattr(self.foe, "react"):
            self.foe.react = None   # the real-time bot, turn by turn: nothing is timed
        self.counter = EnergyCounter()
        self.cv = threading.Condition()
        # Your presses since the last turn.
        self.intent: tuple[str, int] | None = None
        self.choosing = False        # turn by turn: waiting for your action
        self.waiting_next = False    # turn by turn, stepping: a locked turn waits for Next
        self.next_pressed = False
        self.asks = 0                # turn by turn: how many times you've been asked, so the page
                                     # doesn't send one press to two decisions
        # What the page shows.
        self.phase = "countdown"
        self.paused = self.stopped = self.forfeited = False
        self.prompt: dict | None = None
        self.answer = None
        self.snap: dict = {}
        self.feed: list[dict] = []   # what happened, but fast moves
        self.fx: list[dict] = []     # fast move hits, for the page to flash
        self.marks: list[dict] = []  # the battle so far, for the page's timeline strip
        self.events = 0
        self.knocked: dict[int, str] = {}   # per side: what just took its Pokémon to 0 HP, for the faint line
        self.hint: str | None = None
        self.result: dict | None = None
        self.error: str | None = None
        self.seq = 0
        self.battle: Battle | None = None

    # Running -------------------------------------------------------------------------------

    def start_thread(self) -> threading.Thread:
        th = threading.Thread(target=self.run, daemon=True)
        th.start()
        return th

    def run(self) -> None:
        try:
            self._run()
        except Quit:
            if self.forfeited and self.battle is not None:
                self._finish(self.battle, forfeit=True)
                return
            with self.cv:
                self.phase = "quit"
                self.prompt = None
                self.seq += 1
        except Exception:   # show it on the page rather than leave it hanging
            with self.cv:
                self.phase, self.error = "error", traceback.format_exc()
                self.seq += 1

    def _run(self) -> None:
        gd = self.gd
        b = self.battle = Battle([build_team(gd, self.ours), build_team(gd, list(gd.teams[self.theirs].spec))],
                                 seed=self.seed)
        players = [Recorder(self, 0, self.decisions), Recorder(self.foe, 1, self.decisions)]
        if hasattr(self.foe, "start"):
            self.foe.start(1)
        if self.coach:
            self.coach.start(0)
        observers = [o for o in (self, self.foe, self.coach) if o is not None and hasattr(o, "observe")]
        for o in observers:
            o.observe(b.log)
        self._publish()
        if self.mode == "realtime":
            self._wait(b, COUNTDOWN)
        with self.cv:
            self.phase = "play"
        mark, pause = time.monotonic(), 0.0
        while not b.done:
            pausing = bool(b.pause)   # the pause after a charged move: free switches, no turn goes by
            for o in observers:
                if hasattr(o, "before_turn") and not pausing:
                    o.before_turn(View(b, o.side))
            free = b.sides[0].busy_until <= b.turn and (not pausing or 0 in b.pause)
            hint = None
            if self.coach and free:
                hint = self._describe(b.view(0), self.coach.act(b.view(0)))
            with self.cv:
                self.hint = hint
            self._publish()
            if self.mode == "realtime":
                self._wait(b, pause - (time.monotonic() - mark))
            elif not free and not pausing:
                self._locked_turn()   # free turns wait in act() for your choice
            start = len(b.log)
            b.step(players)
            new = b.log[start:]
            for o in observers:
                o.observe(new)
            self._publish()
            mark = time.monotonic()
            pause = TURN_SECONDS / self.speed if new or not pausing else 0.0
            if any(e.kind == "charged" for e in new):
                pause += CHARGE_PAUSE
            if any(e.kind == "faint" for e in new):
                pause += FAINT_PAUSE
        self._finish(b)

    def _finish(self, b: Battle, forfeit: bool = False) -> None:
        """The result, the line in games.jsonl, and the whole battle. A forfeit is a loss; its
        battle ends at the last turn that finished, which is what `replay` plays back."""
        gd = self.gd
        winner = "them" if forfeit else {0: "you", 1: "them", -1: "tie"}[b.winner]
        result = {
            "winner": winner, "forfeit": forfeit, "turn": b.turn,
            "text": "You forfeited." if forfeit else {"you": "You win!", "them": "You lose.", "tie": "A tie."}[winner],
            "their_team": [gd.species[s].name for s in gd.teams[self.theirs].species],
            "their_mons": [{"id": s, "dex": gd.species[s].dex, "name": gd.species[s].name}
                           for s in gd.teams[self.theirs].species],
            "their_label": label(gd, self.theirs),
            "opponent": self.opponent,
            "timeline": render(b, ("You", "Them")),
            "left": [b.sides[0].remaining(), b.sides[1].remaining()],
            "timeout": not forfeit and b.clock >= TIME_LIMIT_TURNS,
        }
        with self.cv:
            self.result, self.phase, self.prompt, self.hint = result, "over", None, None
            self.seq += 1
        stamp = time.strftime("%Y-%m-%d-%H%M%S")
        saved = None
        if self.battles_dir:
            self.battles_dir.mkdir(parents=True, exist_ok=True)
            saved = self.battles_dir / f"{stamp}-{self.seed}.json"
            battle = {"version": 1, "rules": RULES, "format": FORMAT, "time": stamp, "you": self.you_label,
                      "lead": self.lead,
                      "them": label(gd, self.theirs), "opponent": self.opponent, "mode": self.mode,
                      "rollouts": self.rollouts, "teams": [[list(m) for m in self.ours],
                                                           [list(m) for m in gd.teams[self.theirs].spec]],
                      "seed": self.seed, "winner": winner, "forfeit": forfeit, "turns": b.turn,
                      "decisions": self.decisions}
            saved.write_text(json.dumps(battle))
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            row = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "you": self.you_label, "lead": self.lead,
                   "them": label(gd, self.theirs), "opponent": self.opponent, "blind": self.blind,
                   "rollouts": self.rollouts, "mode": self.mode, "speed": self.speed, "custom": self.custom,
                   "shield_secs": self.shield_secs,
                   "coach": self.coach is not None, "winner": winner, "left": result["left"],
                   "turns": b.turn, "timeout": result["timeout"], "forfeit": forfeit, "seed": self.seed,
                   "rules": RULES, "bots": BOTS, "team": [list(m) for m in self.spec],
                   "battle": saved.name if saved else None}
            with self.log_path.open("a") as f:
                f.write(json.dumps(row) + "\n")
            key = (self.opponent, team_text(gd, self.spec, self.you_label, self.custom))
            mine = [r for r in record(self.log_path, gd) if (r["opponent"], r["team"]) == key]
            total = [r for r in bot_record(self.log_path) if r["opponent"] == self.opponent]
            with self.cv:
                self.result["record"] = mine[0] if mine else None
                self.result["bot_record"] = total[0] if total and total[0]["games"] else None
                self.seq += 1

    def _sleep(self, secs: float) -> None:
        """Waits `secs` of unpaused time, or returns at once when not pacing (tests)."""
        if not self.pace:
            if self.stopped:
                raise Quit
            return
        end = time.monotonic() + secs
        with self.cv:
            while True:
                if self.stopped:
                    raise Quit
                if self.paused:
                    left = end - time.monotonic()
                    while self.paused and not self.stopped:
                        self.cv.wait(0.1)
                    end = time.monotonic() + max(left, 0.0)
                    continue
                left = end - time.monotonic()
                if left <= 0:
                    return
                self.cv.wait(min(left, 0.05))

    def _wait(self, b: Battle, secs: float) -> None:
        """Real time: the wait before a turn. A bot that thinks ahead (realtime.RealTime) spends it
        thinking, a slice at a time so that pausing or quitting still takes effect at once."""
        end = time.monotonic() + secs
        ponder = getattr(self.foe, "ponder", None)
        if ponder is not None and self.pace:
            view = View(b, 1)
            while not self.stopped and not self.paused:
                left = end - time.monotonic()
                if left <= 0.005 or not ponder(view, min(left, 0.05)):
                    break
        self._sleep(end - time.monotonic())

    def _locked_turn(self) -> None:
        """Turn by turn: a turn your fast move is still going, shown for step_secs or until Next."""
        if self.step_secs is not None or not self.pace:
            self._sleep(self.step_secs or 0.0)
            return
        with self.cv:
            self.waiting_next, self.next_pressed = True, False
            self.seq += 1
            while not self.next_pressed and not self.stopped:
                self.cv.wait(0.1)
            self.waiting_next = False
            self.seq += 1
            if self.stopped:
                raise Quit

    def _ask(self, prompt: dict, secs: float | None, default):
        """Shows a prompt and waits for the answer, up to `secs` of unpaused time (None: no limit)."""
        if not self.pace and not secs:
            return default
        with self.cv:
            self.answer = None
            self.prompt = dict(prompt, left=secs)
            self.seq += 1
            last = time.monotonic()
            while self.answer is None and not self.stopped and (secs is None or self.prompt["left"] > 0):
                self.cv.wait(0.05)
                now = time.monotonic()
                if secs is not None and not self.paused:
                    self.prompt["left"] -= now - last
                last = now
            answer, self.answer, self.prompt = self.answer, None, None
            self.seq += 1
            if self.stopped:
                raise Quit
        return default if answer is None else answer

    # The controller for side 0 --------------------------------------------------------------

    def start(self, side: int) -> None:
        assert side == 0

    def observe(self, events) -> None:
        lines, marks = [], []
        for e in events:
            if e.side == 1:
                self.counter.observe(e)
            else:
                self.counter.own(e)
            line = self._line(e)
            if line:
                lines.append(line)
            mark = self._mark(e)
            if mark:
                marks.append(mark)
        with self.cv:
            for line in lines:
                line["id"] = self.events
                self.events += 1
                (self.fx if line["kind"] == "fast" else self.feed).append(line)
            del self.fx[:-8]
            self.marks.extend(marks)
            del self.marks[:-120]

    def act(self, view: View):
        if self.mode == "turns":
            return self._choose(view)
        with self.cv:
            if self.stopped:
                raise Quit
            legal = view.legal_actions()
            if view.pause:   # a switch you pressed during the charged move's pause; anything else waits
                if self.intent in legal:
                    choice, self.intent = self.intent, None
                    return choice
                return WAIT
            choice, self.intent = self.intent, None
            if choice not in legal:   # a charged move it can't afford, or a switch it can't make
                choice = None
            if choice is None:   # auto attack, always on: a fast move whenever nothing else was pressed
                choice = FAST
            return choice

    def _choose(self, view: View):
        """Turn by turn: waits for a legal action. Presses made while you weren't being asked are
        ignored (see press), so nothing you pressed during a fast move carries over."""
        legal = view.legal_actions()
        with self.cv:
            self.intent, self.choosing = None, True
            self.asks += 1
            self.seq += 1
        self._publish()
        with self.cv:
            try:
                while True:
                    if self.stopped:
                        raise Quit
                    choice, self.intent = self.intent, None
                    if choice in legal:
                        return choice
                    if view.pause and choice is not None:
                        return WAIT   # in the pause, a fast or charged move means stay in
                    self.cv.wait(0.1)
            finally:
                self.choosing = False
                self.seq += 1

    def shield(self, view: View, move) -> bool:
        if view.mon.form == "disguised":
            return False   # Mimikyu's Disguise takes it for free
        self._publish()
        return bool(self._ask(self._shield_prompt(view, move), self.shield_secs, False))

    def _shield_prompt(self, view: View, move=None) -> dict:
        """What the shield prompt shows: that a charged move is coming and from whom, not which
        move, as in the game; you see it once you've decided. With ManGo info, the moves it could
        be (their likely moves they have the counted energy for) and what each would do to you.
        The coach decides blind, as you do: `move` (the real one) only tells it what they paid."""
        mon, foe = view.mon, view.foe_species
        could = self._could_be(view)
        prompt = {"kind": "shield", "attacker": foe.name, "hp": mon.hp, "shields": view.me.shields}
        tie = getattr(self.battle, "tie", None)
        if tie:   # you both threw this turn: who won CMP (never which move theirs is)
            (first, m1), (_, m2) = tie["order"]
            why = "higher attack" if tie["by"] == "attack" else "a coin flip, equal attack"
            prompt["cmp"] = {"first": "them" if first == 1 else "you", "why": why,
                             "yours": self.gd.moves[m1 if first == 0 else m2].name}
            if first == 0:   # yours already landed: whether they shielded it, as the screen showed
                hit = next((e for e in reversed(self.battle.log or []) if e.kind == "charged" and e.side == 0), None)
                if hit is not None and hit.turn == view.turn:
                    prompt["cmp"]["result"] = ("shielded" if hit.info["shielded"] else "disguise" if hit.info["disguise"]
                                               else hit.info["damage"])
            i = view.queued_after
            if i is not None and self.info:   # yours comes next if you survive: what it would do
                hit = damage(mon.charged[i], mon.species, foe, mon.atk_stage, view.foe_stages[1])
                prompt["cmp"].update({"damage": hit, "ko": hit >= view.foe_hp})
        if self.info:
            prompt["could_be"] = []
            for m in could:
                hit = damage(m, foe, mon.species, view.foe_stages[0], mon.def_stage)
                prompt["could_be"].append({"name": m.name, "type": m.type, "damage": hit, "ko": hit >= mon.hp})
        if self.coach and move is not None:
            prompt["hint"] = "shield" if self.coach.shield(view, move) else "take it"
        return prompt

    def _could_be(self, view: View) -> list:
        """The charged moves a throw could be: their likely ones they have the counted energy for
        (all of their likely ones if the count says none)."""
        _, _, likely = self._likely_moves(view)
        likely = [view.foe_in_form(m) for m in likely]   # Morpeko's Aura Wheel: Dark while it's Hangry
        energy = self.counter.energy.get(view.foe_species.id, 0)
        return [m for m in likely if energy >= m.energy] or likely

    def replace(self, view: View) -> int:
        bench = view.me.bench()
        if len(bench) == 1:
            return bench[0]
        prompt = {"kind": "replace", "fainted": view.mon.species.name,
                  "options": [{"i": i, "name": view.me.mons[i].species.name, "hp": view.me.mons[i].hp,
                               "max": view.me.mons[i].max_hp} for i in bench]}
        if self.coach:
            pick = self.coach.replace(view)
            prompt["hint"] = view.me.mons[pick].species.name if pick in bench else None
        self._publish()
        pick = self._ask(prompt, self.replace_secs, bench[0])
        return pick if pick in bench else bench[0]

    # From the page ---------------------------------------------------------------------------

    def press(self, msg: dict) -> None:
        do = msg.get("do")
        with self.cv:
            # Turn by turn, an action counts only while you're being asked for one.
            accept = self.mode == "realtime" or self.choosing
            if do == "fast" and accept and self.mode == "turns":   # in real time, auto attack throws them
                self.intent = FAST
            elif do == "wait" and accept:
                self.intent = WAIT
            elif do == "charged" and accept:
                self.intent = ("charged", int(msg["i"]))
            elif do == "switch" and accept:
                self.intent = ("switch", int(msg["i"]))
            elif do == "next":
                self.next_pressed = True
            elif do == "shield" and self.prompt and self.prompt["kind"] == "shield":
                self.answer = bool(msg.get("on"))
            elif do == "replace" and self.prompt and self.prompt["kind"] == "replace":
                if int(msg["i"]) in [o["i"] for o in self.prompt["options"]]:
                    self.answer = int(msg["i"])
            elif do == "pause":
                self.paused = bool(msg.get("on", not self.paused))
            elif do == "speed":
                self.speed = min(2.0, max(0.1, float(msg["x"])))
            elif do == "quit":
                self.stopped = True
            elif do == "forfeit" and self.phase in ("countdown", "play"):
                self.forfeited = self.stopped = True
            self.seq += 1
            self.cv.notify_all()

    def state(self) -> dict:
        with self.cv:
            queued = None
            if self.intent:
                queued = list(self.intent)
            return {
                "phase": self.phase, "seq": self.seq, **self.snap,
                "paused": self.paused, "queued": queued,
                "speed": self.speed, "info": self.info, "coach": self.coach is not None,
                "mode": self.mode, "step_secs": self.step_secs, "choosing": self.choosing,
                "waiting_next": self.waiting_next, "ask": self.asks, "marks": self.marks[-80:],
                "prompt": None if self.prompt is None else dict(self.prompt),
                "feed": self.feed[-40:], "fx": list(self.fx), "hint": self.hint, "result": self.result, "error": self.error,
                "opponent": self.opponent if (self.result or not self.blind) else "hidden",
                "opponent_note": OPPONENTS.get("blind" if self.blind and not self.result else self.opponent, ""),
            }

    # What the screen shows --------------------------------------------------------------------

    def _publish(self) -> None:
        """Called from the game thread only: builds what side 0 sees, for `state()` to hand out."""
        snap = self._snap(self.battle.view(0))
        with self.cv:
            self.snap = snap
            self.seq += 1

    def _snap(self, view: View) -> dict:
        gd, me, t = self.gd, view.me, view.turn
        foe = view.foe_species
        foe_atk, foe_def = view.foe_stages
        mons = []
        for i, m in enumerate(me.mons):
            d = {"i": i, "id": m.species.id, "dex": m.species.dex, "name": m.species.name,
                 "types": list(m.species.types), "hp": m.hp, "max": m.max_hp,
                 "energy": m.energy, "form": m.form, "fast": move_info(m.fast),
                 "charged": [move_info(c) for c in m.charged], "atk": m.atk_stage, "def": m.def_stage}
            if self.info and i == me.active:
                d["fast"]["damage"] = damage(m.fast, m.species, foe, m.atk_stage, foe_def)
                for c, ci in zip(m.charged, d["charged"]):
                    ci["damage"] = damage(c, m.species, foe, m.atk_stage, foe_def)
            mons.append(d)
        seen = []
        for sid, s in view.foe_seen().items():   # only Pokémon that have come in, in the order they did
            sp = gd.species[sid]
            seen.append({"id": sid, "dex": sp.dex, "name": sp.name, "types": list(sp.types),
                         "hp": view.foe_hp_of(sid), "max": sp.hp,
                         "active": sid == foe.id, "fast": s["fast"].name if s["fast"] else None,
                         "charged": [gd.moves[c].name for c in sorted(s["charged"])],
                         "energy": self.counter.energy.get(sid, 0) if self.info else None})
        return {
            "turn": t, "left": max(0, TIME_LIMIT_TURNS - view.clock) * TURN_SECONDS, "max_energy": MAX_ENERGY,
            "me": {"active": me.active, "shields": me.shields, "switch": me.switch_timer * TURN_SECONDS,
                   "pause": view.pause,
                   "busy": max(0, me.busy_until - t), "started": me.busy_until - me.mon.fast.turns,
                   "due": me.fast_due - t if me.fast_due >= t else -1, "mons": mons},
            "foe": {"id": foe.id, "dex": foe.dex, "name": foe.name, "types": list(foe.types),
                    "hp": view.foe_hp, "max": foe.hp,
                    "shields": view.foe_shields, "remaining": view.foe_remaining, "form": view.foe_form_of(foe.id),
                    "atk": foe_atk, "def": foe_def,
                    "energy": self.counter.energy.get(foe.id, 0) if self.info else None,
                    "switch": max(0, self.counter.switch_ready - t) * TURN_SECONDS if self.info else None,
                    "due": view.foe_timer[1],   # their fast move in progress lands in this many turns (-1: none)
                    "likely": self._likely(view) if self.info else None,
                    "seen": seen},
        }

    def _likely_moves(self, view: View):
        """(what you've seen of it, fast move, two charged moves) ManGo expects the Pokémon they
        have in to run: the ones you've seen; then the moveset it runs most on the teams their team
        comes from (PvPoke's top teams, or the ones you faced), among those that fit what you've
        seen; then PvPoke's moveset for it, then its most used."""
        gd, sp = self.gd, view.foe_species
        seen = view.foe_seen().get(sp.id, {"fast": None, "charged": set()})
        source = gd.teams[self.theirs].source
        weights: dict = {}
        for t in gd.teams:
            if t.source != source:
                continue
            for sid, f, cs in t.spec:
                if sid == sp.id and (not seen["fast"] or f == seen["fast"].id) and seen["charged"] <= set(cs):
                    weights[f, tuple(cs)] = weights.get((f, tuple(cs)), 0.0) + max(t.usage, 1e-4)
        listed_fast, listed_charged = max(weights, key=weights.get) if weights else (None, ())
        fast = seen["fast"] or gd.moves.get(listed_fast) or gd.moves.get(sp.moveset[0]) \
            or gd.moves[movepool(gd, sp.id)[0][0]]
        order = sorted(seen["charged"]) + list(listed_charged) + list(sp.moveset[1:]) + movepool(gd, sp.id)[1]
        picked: list[str] = []
        for m in order:
            if m in gd.moves and m not in picked:
                picked.append(m)
        return seen, fast, [gd.moves[m] for m in picked[:2]]

    def _likely(self, view: View) -> dict:
        """What ManGo shows for the Pokémon they have in: its fast move and two charged moves
        (_likely_moves), each with how many of their fast moves until they can throw it, from
        their counted energy."""
        seen, fast, moves = self._likely_moves(view)
        energy = self.counter.energy.get(view.foe_species.id, 0)
        charged = []
        for mv in moves:
            need = max(0, math.ceil((mv.energy - energy) / fast.energy_gain)) if fast.energy_gain else 0
            now = view.foe_in_form(mv)   # as it would throw it now: Morpeko's Aura Wheel is Dark while Hangry
            charged.append({"name": now.name, "type": now.type, "energy": mv.energy, "seen": mv.id in seen["charged"],
                            "ready": energy >= mv.energy, "fast": need, "turns": need * fast.turns})
        return {"fast": {"name": fast.name, "type": fast.type, "turns": fast.turns, "gain": fast.energy_gain,
                         "seen": seen["fast"] is not None}, "charged": charged, "energy": energy}

    def _line(self, e) -> dict | None:
        gd = self.gd
        who = "you" if e.side == 0 else "them"
        whose = "Your" if e.side == 0 else "Their"
        name = gd.species[e.species].name
        if e.kind in ("fast", "charged", "gulp") and e.info.get("target_hp", 1) - e.info.get("damage", 0) <= 0:
            # It takes their Pokémon to 0 HP: the faint line says so.
            what = ("Gulp Missile" if e.kind == "gulp" else e.move.name + (" (fast move)" if e.kind == "fast" else ""))
            self.knocked[1 - e.side] = f"{whose.lower()} {name}'s {what}"
        if e.kind == "fast":
            return {"kind": "fast", "who": who, "turn": e.turn, "damage": e.info["damage"]}
        if e.kind == "enter":
            if e.info.get("lead"):
                return {"kind": "enter", "who": who, "turn": e.turn, "text": f"{whose} lead: {name}"}
            how = " (free switch, after the charged move)" if e.info.get("free") else " (switch)" if e.info.get("switch") else ""
            return {"kind": "enter", "who": who, "turn": e.turn, "text": f"{whose} {name} comes in{how}"}
        if e.kind == "charged":
            how = ("shielded" if e.info["shielded"] else "blocked by Disguise" if e.info["disguise"]
                   else f"{e.info['damage']} damage")
            text = f"{whose} {name} used {e.move.name}: {how}"
            if e.info.get("cmp"):
                # Both threw on the same turn: say who went first, and why.
                other, other_name = ("Their" if e.side == 0 else "Your"), gd.species[e.info["target"]].name
                why = "higher attack" if e.info["cmp_by"] == "attack" else "a coin flip, equal attack"
                if e.info["cmp"] == "first":
                    text = f"CMP: both threw at once and {whose.lower()} {name} went first ({why}). " + text
                    if e.info.get("cmp_canceled"):
                        text += f". {other} {other_name}'s {gd.moves[e.info['cmp_canceled']].name} never went off"
                else:
                    text = f"CMP: both threw at once and {other.lower()} {other_name} went first ({why}). " + text
            # The type it hit with, which can differ from the move as listed (Morpeko's Aura Wheel).
            return {"kind": "charged", "who": who, "turn": e.turn, "type": e.info.get("type", e.move.type),
                    "damage": e.info["damage"],
                    "shielded": e.info["shielded"], "cmp": e.info.get("cmp"), "text": text}
        if e.kind == "gulp":
            return {"kind": "gulp", "who": who, "turn": e.turn, "damage": e.info["damage"],
                    "text": f"{whose} Cramorant's Gulp Missile: {e.info['damage']} damage"}
        if e.kind == "faint":
            by = self.knocked.pop(e.side, None)
            return {"kind": "faint", "who": who, "turn": e.turn,
                    "text": f"{whose} {name} fainted" + (f", knocked out by {by}" if by else "")}
        return None

    @staticmethod
    def _mark(e) -> dict | None:
        """One thing on the timeline strip: a fast move from its start to the turn it registered,
        a charged move (and the shield on the other side), a faint, a switch or a replacement."""
        if e.kind == "fast":
            return {"k": "fast", "s": e.side, "t0": max(0, e.info.get("started", e.turn)), "t1": e.turn}
        if e.kind == "charged":
            return {"k": "charged", "s": e.side, "t0": e.turn, "type": e.info.get("type", e.move.type), "move": e.move.name,
                    "shielded": e.info["shielded"]}
        if e.kind in ("faint", "gulp"):
            return {"k": e.kind, "s": e.side, "t0": e.turn}
        if e.kind == "enter" and e.turn > 0:
            return {"k": "switch" if e.info.get("switch") else "in", "s": e.side, "t0": e.turn}
        return None

    @staticmethod
    def _describe(view: View, a) -> str:
        kind, arg = a
        if kind == "charged":
            return f"throw {view.mon.charged[arg].name}"
        if kind == "switch":
            return f"switch to {view.me.mons[arg].species.name}" + (" (free)" if view.pause else "")
        if view.pause:
            return "stay in"
        return {"fast": "fast move", "wait": "wait"}[kind]


# Your record ----------------------------------------------------------------------------------

def team_text(gd, spec, label_: str, custom: bool) -> str:
    """Your team as the record shows it: its label and its Pokémon, in team order."""
    names = " / ".join(gd.species[sid].name for sid, _, _ in spec)
    return (f"{label_}: " if label_ != "own" else "your own: ") + names + (" (your moves)" if custom and label_ != "own" else "")


def _row_team(row: dict, battles: Path | None):
    """A record line's team in its own order: saved with it, or from its battle (undoing the lead)."""
    if row.get("team"):
        return row["team"]
    if battles and row.get("battle") and (battles / row["battle"]).exists():
        lead = json.loads((battles / row["battle"]).read_text())["teams"][0]
        k = row.get("lead", 1)
        return lead[1:k] + [lead[0]] + lead[k:]
    return None


def _games(path: Path | None) -> list[dict]:
    if path and path.exists():
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return []


def _tally(rs: list[dict]) -> dict:
    """Games, wins, losses, ties, win rate (a tie counts half) and its standard error."""
    xs = [{"you": 1.0, "tie": 0.5, "them": 0.0}[r["winner"]] for r in rs]
    if not xs:
        return {"games": 0, "wins": 0, "ties": 0, "losses": 0, "rate": None, "se": None}
    m = sum(xs) / len(xs)
    se = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1) / len(xs)) if len(xs) > 1 else None
    return {"games": len(xs), "wins": xs.count(1.0), "ties": xs.count(0.5), "losses": xs.count(0.0), "rate": m, "se": se}


def bot_record(path: Path | None = LOG) -> list[dict]:
    """Your record against each bot, all your teams together: one row for every bot you can pick
    (none for "blind", whose games count for the bot it turned out to be), even with no games yet,
    then "<bot> (blind)" for the blind games against each."""
    rows = _games(path)
    names = [k for k in OPPONENTS if k != "blind"]
    names += sorted({f"{r['opponent']} (blind)" for r in rows if r.get("blind")})
    names += sorted({r["opponent"] for r in rows} - set(names))   # a bot no longer offered
    out = []
    for name in names:
        rs = [r for r in rows if r["opponent"] == name or (r.get("blind") and f"{r['opponent']} (blind)" == name)]
        out.append({"opponent": name, **_tally(rs)})
    return out


def record(path: Path | None = LOG, gd=None) -> list[dict]:
    """Per opponent (the real one, for blind games) and team you played: games, wins, losses, ties,
    win rate (a tie counts half) and its standard error, then all your teams together for each
    opponent ("team": "all teams"). Blind games are also counted on their own. Without `gd`, teams
    are shown by label. `bot_record` has the totals for every bot."""
    rows = _games(path)
    battles = path.parent / "battles" if path else None
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        spec = _row_team(r, battles) if gd is not None else None
        team = team_text(gd, spec, r.get("you", "?"), r.get("custom", False)) if spec else r.get("you", "?")
        names = [r["opponent"]] + ([f"{r['opponent']} (blind)"] if r.get("blind") else [])
        for name in names:
            groups.setdefault((name, team), []).append(r)
            groups.setdefault((name, "all teams"), []).append(r)
    out = [{"opponent": name, "team": team, **_tally(rs)}
           for (name, team), rs in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] == "all teams", kv[0][1]))]
    # "All teams" only when you've played that opponent with more than one team.
    teams_per = {}
    for r in out:
        if r["team"] != "all teams":
            teams_per[r["opponent"]] = teams_per.get(r["opponent"], 0) + 1
    return [r for r in out if r["team"] != "all teams" or teams_per.get(r["opponent"], 0) > 1]


def purge_old_rules(log: Path | None = LOG, battles: Path | None = BATTLES) -> tuple[int, int]:
    """Deletes the saved battles and record lines from earlier battle rules (RULES), so your record
    and what the bot learns from only hold games played under the rules it has now, and the record
    lines from earlier bots (BOTS), so your record is against the bots as they are now. Returns how
    many battles and games went."""
    gone_battles = gone_games = 0
    if battles and battles.exists():
        for path in sorted(battles.glob("*.json")):
            try:
                rules = json.loads(path.read_text()).get("rules", 1)
            except (OSError, ValueError):
                continue
            if rules != RULES:
                path.unlink()
                gone_battles += 1
    if log and log.exists():
        lines = [line for line in log.read_text().splitlines() if line.strip()]
        keep = [line for line in lines
                if json.loads(line).get("rules", 1) == RULES and json.loads(line).get("bots", 0) == BOTS]
        gone_games = len(lines) - len(keep)
        if gone_games:
            log.write_text("".join(line + "\n" for line in keep))
    return gone_battles, gone_games


def print_record(path: Path = LOG) -> None:
    rs = record(path, gamedata.use(FORMAT))
    if not rs:
        print(f"No games yet ({path}).")
        return
    bots = [r for r in bot_record(path) if r["games"]]
    print(f"{'bot':<26}{'games':>6}{'W-L-T':>10}   your win rate")
    for r in bots:
        se = f" ± {r['se']:.2f}" if r["se"] is not None else ""
        print(f"{r['opponent']:<26}{r['games']:>6}{r['wins']:>4}-{r['losses']}-{r['ties']:<4}  {r['rate']:.2f}{se}")
    print()
    width = max(len(r["team"]) for r in rs)
    print(f"{'opponent':<22}{'your team':<{width + 2}}{'games':>6}{'W-L-T':>10}   your win rate")
    for r in rs:
        se = f" ± {r['se']:.2f}" if r["se"] is not None else ""
        print(f"{r['opponent']:<22}{r['team']:<{width + 2}}{r['games']:>6}{r['wins']:>4}-{r['losses']}-{r['ties']:<4}"
              f"  {r['rate']:.2f}{se}")


# The web server -------------------------------------------------------------------------------

class Arena:
    game_class = Game   # what `new` starts: arena_web swaps in a game the browser drives without threads

    def __init__(self, gd, prior, log: Path | None = LOG, battles: Path | None = BATTLES):
        self.gd, self.prior, self.log, self.battles = gd, prior, log, battles
        self.game: Game | None = None
        self.lock = threading.Lock()

    def setup(self) -> dict:
        gd = self.gd

        def teams(source):
            return [{"value": label(gd, k), "text": f"{label(gd, k)}  {short(gd, gd.teams[k])}",
                     "members": [gd.species[s].name for s in gd.teams[k].species],
                     "spec": [[sid, fast, list(charged)] for sid, fast, charged in gd.teams[k].spec]}
                    for k in gd.team_pool(source)]
        species, moves = {}, {}
        for sid, sp in gd.species.items():   # every Pokémon, for building your own team
            fast, charged = movepool(gd, sid)
            if not fast or not charged:
                continue
            default = [sp.moveset[0] if sp.moveset[0] in fast else fast[0],
                       [m for m in sp.moveset[1:] if m in charged][:2] or charged[:1]]
            species[sid] = {"name": sp.name, "dex": sp.dex, "fast": fast, "charged": charged, "moveset": default,
                            "twin": twin(gd, sid)}
            for m in fast + charged:
                moves[m] = move_info(gd.moves[m])
        return {"mine": teams("mine"), "pvpoke": teams("pvpoke"), "faced": teams("faced"),
                "species": species, "moves": moves,
                "opponents": [{"value": k, "text": v} for k, v in OPPONENTS.items()], "record": record(self.log, gd),
                "bots": bot_record(self.log)}

    def new(self, msg: dict) -> None:
        gd = self.gd
        rng = random.Random()
        own = msg.get("you") == "own"
        mine = None if own else team_by_label(gd, msg.get("you") or label(gd, (gd.team_pool("mine") or gd.team_pool("pvpoke"))[0]))
        them = msg.get("them") or "random-pvpoke"
        if them.startswith("random-"):
            pool = [k for k in gd.team_pool(them.removeprefix("random-")) if k != mine]
            theirs = rng.choice(pool)
        else:
            theirs = team_by_label(gd, them)
        opponent = msg.get("opponent") or "planner-list"
        if opponent not in OPPONENTS:
            raise ValueError(f"unknown opponent {opponent!r}")
        lead, rollouts = int(msg.get("lead") or 1), int(msg.get("rollouts") or 12)
        if lead not in (1, 2, 3) or not 1 <= rollouts <= 256:
            raise ValueError("lead is 1 to 3, rollouts 1 to 256")
        step = msg.get("step_secs", 0.4)
        if own:
            spec = own_team(gd, msg.get("team"))
        elif msg.get("team"):
            spec = listed_team(gd, gd.teams[mine].spec, msg["team"])
        else:
            spec = custom_spec(gd, gd.teams[mine].spec, msg["moves"]) if msg.get("moves") else None
        game = self.game_class(gd, self.prior, mine, theirs, lead=lead, opponent=opponent, rollouts=rollouts, spec=spec,
                    mode=msg.get("mode") or "turns",
                    step_secs=None if step in (None, "step") else min(3.0, max(0.0, float(step))),
                    speed=min(2.0, max(0.1, float(msg.get("speed") or 1.0))),
                    coach=bool(msg.get("coach")), info=bool(msg.get("info", True)), log=self.log,
                    battles=self.battles)
        with self.lock:
            if self.game:
                self.game.press({"do": "quit"})
            self.game = game
        game.start_thread()

    def state(self) -> dict:
        with self.lock:
            game = self.game
        return game.state() if game else {"phase": "setup"}

    def press(self, msg: dict) -> None:
        with self.lock:
            game = self.game
            if game and msg.get("do") == "quit" and game.phase in ("over", "error", "quit"):
                self.game = None   # back to the setup screen
                return
        if game:
            game.press(msg)


def team_by_label(gd, text: str) -> int:
    try:
        return team_index(gd, text)
    except SystemExit as e:   # top_teams is a command line tool
        raise ValueError(str(e)) from None


def make_handler(arena: Arena):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body: bytes, ctype: str = "application/json", code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(json.dumps(obj).encode(), code=code)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/setup":
                self._json(arena.setup())
            elif path == "/api/state":
                self._json(arena.state())
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            path = self.path.split("?")[0]
            try:
                n = int(self.headers.get("Content-Length") or 0)
                msg = json.loads(self.rfile.read(n) or b"{}")
                if path == "/api/new":
                    arena.new(msg)
                elif path == "/api/press":
                    arena.press(msg)
                else:
                    return self._json({"error": "not found"}, 404)
            except (ValueError, KeyError, TypeError) as e:
                return self._json({"error": str(e)}, 400)
            self._json({"ok": True})

    return Handler


def lan_address() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))   # no packet is sent; this just picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return "your-computer's-address"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8228)
    ap.add_argument("--phone", action="store_true", help="also listen on your Wi-Fi, to play from your phone")
    ap.add_argument("--no-open", action="store_true", help="don't open a browser")
    ap.add_argument("--record", action="store_true", help="print your record here and exit")
    ap.add_argument("--log", type=Path, default=LOG, help=f"where finished games go (default {LOG})")
    args = ap.parse_args()
    battles, games = purge_old_rules(args.log, args.log.parent / "battles")
    if battles:
        print(f"Battle rules {RULES}: deleted {battles} saved battles and {games} games from earlier rules. "
              "Your record starts over.")
    elif games:
        print(f"Bots version {BOTS}: cleared {games} games against earlier bots from your record, which starts "
              "over. The saved battles stay.")
    if args.record:
        print_record(args.log)
        return
    gd = gamedata.use(FORMAT)
    # Every Pokémon in the data can be on your team, rare ones just less likely (weighted by rank).
    arena = Arena(gd, TeamPrior(gd, top_n=len(gd.ranked)), log=args.log, battles=args.log.parent / "battles")
    server = ThreadingHTTPServer(("0.0.0.0" if args.phone else "127.0.0.1", args.port), make_handler(arena))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Arena at {url}" + (f"  (on your phone: http://{lan_address()}:{args.port}/)" if args.phone else ""))
    print("Ctrl+C to stop.")
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
