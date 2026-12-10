"""Our bot against the 3v3 bots of github.com/Solaceonx/pokemon_go, in that project's own engine.

That project is a Great League 3v3 bot built in its own simulator (pogo/battle.py, which reproduces PvPoke's
battles hit for hit). Its players:
  planner  `Planner`: hand-written rules for move choice, timing, baiting, shields, switching, farming and
           sacrifices;
  learner  `Learner`: the Planner, overruled by a trained network (runs/general-decide/q.npz, margin 0.02)
           where it rates another option higher: its best bot;
  engine   `Engine`: a search player over imagined battles, with the trained network and a learned evaluation
           (runs/eval/eval.npz): its strongest player, in the settings its README gives (4 imagined battles,
           20 turns);
  engine-live  the Engine as their live player runs it (website,judge=turn,horizon=40: 32 imagined battles,
           judged at the same turn 40 turns ahead), here without its real-time deadlines.
They see what that project's `View` shows: the opponent's active Pokémon with its energy (countable) and its
moves (standard for the species), and the Pokémon of theirs seen so far.

The battle is theirs. Our bot plays side 0 the way it plays a person, as in experiments.vs_pvpoke: a mirror
of the battle in our engine gives it its `View`, each of their events becomes the event our engine would log,
and the mirror then takes their numbers (HP, energy, shields, stages, timers) so it can't drift. Their rules
differ from ours in two ways that matter to a player:
  - no free switch in the pause after a charged move (the game, PvPoke and our engine have one); our bot is
    never offered it, and can switch only on an ordinary turn, which costs the turn;
  - no waiting: a turn's action is a fast move, a charged move or a switch. Our bot's wait becomes a fast move.
With --their-rules our engine drops both for the whole run (Battle.FREE_SWITCH and Battle.WAITING), so the bot's
search plans with their rules instead of ours.

With --paced, a bot that thinks while the battle waits (pomcp-rt) gets the arena's real-time waits: a countdown,
then before each turn half a second, plus the arena's pauses after a charged move and a faint. Their player
answers when asked, untimed.

Their data is PvPoke's game master of 2026-10-04, from before PvPoke's 2026-12-06 rebalance of 8 moves; ours
is newer. With --our-moves their game data takes our numbers (power, energy, energy gain, length) for every
move where the two differ, in memory only, so both engines play the current moves. Their networks stay as
trained, on the old numbers. Without it, a battle with one of those moves plays out by their numbers while
our bot plans with ours.

Teams, one pool per run:
  ours    our PvPoke top teams without a form-changing Pokémon (their bots were trained and measured without
          Mimikyu, Cramorant, Morpeko and Aegislash; 23 of our 48);
  theirs  that project's own list of strongest teams (data/teams.json), with PvPoke's recommended movesets.
Each pair of teams plays twice, swapped. That project has no license, so none of it is copied here: clone it
and pass its folder.

    git clone --depth 1 --filter=blob:none --sparse https://github.com/Solaceonx/pokemon_go POGO
    (cd POGO && git sparse-checkout set --no-cone /pogo/ /data/ /runs/general-decide/ /runs/eval/)
    python3 -m experiments.vs_pogo POGO --opponent learner --pairs 50
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import random
import sys
import time
from pathlib import Path

from mango_pomdp.battle import Battle
from mango_pomdp.gamedata import MAX_ENERGY, use
from mango_pomdp.match import make_player
from mango_pomdp.team_prior import TeamPrior

from .arena import CHARGE_PAUSE, COUNTDOWN, FAINT_PAUSE, FORMAT, LISTED_SHARE, TURN_SECONDS
from .vs_pvpoke import Game, our_form

ROOT = Path(__file__).resolve().parents[1]


def load_pogo(repo: Path):
    """That project's modules, imported from its folder (after ours, so its files never shadow ours)."""
    sys.path.append(str(repo))
    import pogo.agents
    import pogo.battle
    import pogo.engine
    import pogo.evaluation
    import pogo.gamedata
    import pogo.learner
    return pogo


def use_our_moves(pogo, gd) -> list[str]:
    """Makes every GameData of theirs take our numbers for the moves where the two differ (see the
    module). Returns those moves' ids, filled in as their data loads."""
    cls = pogo.gamedata.GameData
    load, changed = cls.__init__, []

    def init(self, *args, **kwargs):
        load(self, *args, **kwargs)
        for mid, m in list(self.moves.items()):
            ours = gd.moves.get(mid)
            if ours and (m.power, m.energy, m.energy_gain, m.turns) != (ours.power, ours.energy, ours.energy_gain,
                                                                        ours.turns):
                self.moves[mid] = dataclasses.replace(m, power=ours.power, energy=ours.energy,
                                                      energy_gain=ours.energy_gain, turns=ours.turns)
                if mid not in changed:
                    changed.append(mid)

    cls.__init__ = init
    return changed


def tracked_battle(pb):
    """Their Battle, also writing down what happens as structured events (the format experiments.vs_pvpoke's
    Game translates): switches and replacements, charged moves, fast moves landing, faints. Their engine
    resolves a turn as switches, charged moves, fast moves, then faints and replacements."""

    class Tracked(pb.Battle):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, record=True, **kwargs)
            self.events: list[dict] = []
            self._hit = 0
            self._step_turn = None
            self._landed = True

        def step(self) -> None:
            self._step_turn, self._landed = self.turn, False
            super().step()
            self.emit_landings()
            self._step_turn = None

        def _enter(self, i: int, slot: int) -> None:
            replacement = self._step_turn is not None and self.turn != self._step_turn   # after the turn's moves
            if replacement:
                self.emit_landings()
            super()._enter(i, slot)
            self.events.append({"type": "switch", "actor": i, "index": slot, "replacement": replacement})

        def _throw(self, i: int, k: int) -> None:
            me, foe = self.sides[i], self.sides[1 - i]
            slot, tslot, shields = me.active, foe.active, foe.shields
            guard = foe.mon.build.rule
            n = len(self.hits)
            super()._throw(i, k)
            move = me.mon.build.charged[k]
            _, move_id, dealt = self.hits[n]
            shielded = foe.shields < shields
            disguise = bool(not shielded and dealt == 1 and guard and guard.get("effect") == "protect")
            self.events.append({"type": "charged", "actor": i, "slot": slot, "targetSlot": tslot, "move": move_id,
                                "damage": dealt, "energy": -move.energy, "shielded": shielded, "disguise": disguise})
            for side, gulp_id, gulp_dealt in self.hits[n + 1:]:   # Gulp Missile, fired back by the target
                self.events.append({"type": "charged", "actor": side, "slot": tslot, "targetSlot": slot,
                                    "move": gulp_id, "damage": gulp_dealt, "energy": 0, "shielded": False})
            self._hit = len(self.hits)

        def emit_landings(self) -> None:
            """The turn's fast moves that landed, then its faints: once per turn, before any replacement."""
            if self._landed:
                return
            self._landed = True
            for side, move_id, dealt in self.hits[self._hit:]:
                me, foe = self.sides[side], self.sides[1 - side]
                self.events.append({"type": "fast", "actor": side, "slot": me.active, "targetSlot": foe.active,
                                    "move": move_id, "damage": dealt, "energy": me.mon.build.fast.energy_gain})
            self._hit = len(self.hits)
            for s in (0, 1):
                if self.sides[s].mon.hp <= 0:
                    self.events.append({"type": "faint", "actor": s, "index": self.sides[s].active})

    return Tracked


class Recorder:
    """Their player, unchanged; notes the turns it starts a fast move (for our engine's events)."""

    def __init__(self, inner, game_box: list, fast: int):
        self.inner, self.game_box, self.fast = inner, game_box, fast

    def act(self, view):
        a = self.inner.act(view)
        if a == self.fast:
            self.game_box[0].started[1] = self.game_box[0].k
        return a

    def __getattr__(self, name):   # shield, replace, saw_throw, saw_shield, sees_move, clone...
        return getattr(self.inner, name)


class OurSeat:
    """Side 0 of their battle: each question goes to our bot through the mirror."""
    sees_move = True

    def __init__(self, game_box: list):
        self.game_box = game_box

    def act(self, view) -> int:
        return self.game_box[0].act(view)

    def shield(self, view, energy, move) -> bool:
        return self.game_box[0].shield(move)

    def replace(self, view) -> int:
        return self.game_box[0].replace()


class PogoGame(Game):
    """One battle: our bot (side 0) against their player in their engine. The mirror and the translation of
    events are experiments.vs_pvpoke's; the numbers come from their battle object."""

    def __init__(self, gd, bot, ours, theirs, seed: int, pb):
        super().__init__(gd, bot, ours, theirs, seed)
        self.pb = pb
        self.battle = None
        self.k = 0                 # the turn being played (one per step of their engine)
        self.done_events = 0       # their events translated so far
        self.turn_start = len(self.mirror.log)
        self.last_turn: list = []  # the events of the turn just played, for --paced
        self.checks.update({"waits": 0, "replacements_illegal": 0})

    def translate(self, e: dict) -> None:
        super().translate(e)
        if e["type"] == "fast":
            mon = self.mirror.sides[e["actor"]].mons[e["slot"]]
            mon.energy = min(MAX_ENERGY, mon.energy)

    def catch_up(self) -> None:
        b, events = self.mirror, self.battle.events
        b.turn = self.k
        while self.done_events < len(events):
            self.done_events += 1
            self.translate(events[self.done_events - 1])

    def sync_pogo(self) -> None:
        """Their numbers for everything, at the start of turn `self.k` (or during it, at a prompt)."""
        b, pbattle = self.mirror, self.battle
        b.turn, b.clock, b.pause, b.tie = self.k, pbattle.turn, (), None   # their clock counts charged moves
        for s in (0, 1):
            ps, side = pbattle.sides[s], b.sides[s]
            if ps.active != side.active:   # a switch no event showed (shouldn't happen)
                self.enter(s, ps.active, switch=False)
            side.shields, side.switch_timer = ps.shields, ps.switch_wait
            for mon, pm in zip(side.mons, ps.team):
                form = our_form(mon, pm.build.species_id)
                if form != mon.form:
                    mon.set_form(form)
                mon.hp, mon.energy, mon.atk_stage, mon.def_stage = max(0, pm.hp), pm.energy, pm.atk_stage, pm.def_stage
            # busy: turns left on the fast move in progress; it lands on the last of them.
            side.busy_until = self.k + ps.busy
            side.fast_due = self.k + ps.busy - 1 if ps.busy else -1

    def check_pogo(self) -> None:
        """Before syncing: do the translated events leave the mirror where their engine is?"""
        self.checks["turns"] += 1
        for s in (0, 1):
            for mon, pm in zip(self.mirror.sides[s].mons, self.battle.sides[s].team):
                if (mon.hp, mon.energy) != (max(0, pm.hp), pm.energy):
                    self.checks["off"] += 1
                    if len(self.off_examples) < 5:
                        self.off_examples.append(f"turn {self.k} side {s} {mon.species.id}: ours {mon.hp} hp "
                                                 f"{mon.energy} e, theirs {max(0, pm.hp)} hp {pm.energy} e")
                    return

    def advance(self) -> None:
        """A turn went by in their engine: its events become ours, the bot observes them, then the numbers sync."""
        self.catch_up()
        self.last_turn = self.mirror.log[self.turn_start:]
        self.observe(self.last_turn)
        self.check_pogo()
        self.k += 1
        self.sync_pogo()
        self.turn_start = len(self.mirror.log)
        self.before_turn()

    # Their engine asks ------------------------------------------------------------------------

    def act(self, view) -> int:
        pb = self.pb
        self.catch_up()
        self.sync_pogo()
        kind, arg = self.bot.act(self.mirror.view(0))
        self.decisions += 1
        if kind == "wait":
            self.checks["waits"] += 1
        action = (pb.CHARGED[arg] if kind == "charged" else pb.SWITCH[arg] if kind == "switch" else pb.FAST)
        if action not in view.legal():
            self.checks["illegal"] += 1
            if len(self.off_examples) < 8:
                self.off_examples.append(f"turn {self.k}: chose {kind} {arg}, legal {view.legal()}")
            action = pb.FAST
        if action == pb.FAST:
            self.started[0] = self.k
        return action

    def shield(self, move) -> bool:
        self.catch_up()
        self.sync_pogo()
        ours = self.gd.moves.get(move.id)
        return bool(self.bot.shield(self.mirror.view(0), ours)) if ours else True

    def replace(self) -> int:
        self.battle.emit_landings()
        self.catch_up()
        self.sync_pogo()
        i = self.bot.replace(self.mirror.view(0))
        bench = self.battle.sides[0].bench()
        if i not in bench:
            self.checks["replacements_illegal"] += 1
            i = bench[0]
        return i


def their_player(pogo, repo: Path, name: str, seed: int):
    q = lambda: pogo.learner.QNet.load(repo / "runs" / "general-decide" / "q.npz")
    if name == "planner":
        return pogo.agents.Planner(seed=seed)
    if name == "learner":
        return pogo.learner.Learner(q=q(), margin=0.02, seed=seed)
    if name in ("engine", "engine-live"):
        gd = pogo.gamedata.GameData()
        live = {"samples": 32, "horizon": 40, "judge": "turn"} if name == "engine-live" else {"samples": 4}
        return pogo.engine.Engine(pogo.evaluation.Evaluator.load(repo / "runs" / "eval" / "eval.npz"), gd.meta(50),
                                  rollout="bot", edge=0.03, q=q(), margin=0.02, seed=seed, **live)
    raise ValueError(name)


def their_team(pg, spec):
    return [pg.build(sid, [f, *cs]) for sid, f, cs in spec]


def play(pogo, repo, pg, gd, prior, bot_name, opponent, ours, theirs, listed, seed, rollouts, paced=False) -> dict:
    pb = pogo.battle
    bot = make_player(bot_name, gd, prior, seed, rollouts=rollouts, teams=listed, listed_share=LISTED_SHARE)
    box: list = [None]
    game = PogoGame(gd, bot, ours, theirs, seed, pb)
    box[0] = game
    them = Recorder(their_player(pogo, repo, opponent, seed), box, pb.FAST)
    battle = tracked_battle(pb)(their_team(pg, ours), their_team(pg, theirs), OurSeat(box), them, seed=seed)
    game.battle = battle
    t0 = time.monotonic()
    ponder = getattr(bot, "ponder", None) if paced else None
    if ponder:
        ponder(game.mirror.view(0), COUNTDOWN)
    while battle.winner is None:
        battle.step()
        game.advance()
        if ponder and battle.winner is None:   # the arena's wait before the next turn (no pause in their rules)
            new = game.last_turn
            wait = (TURN_SECONDS + CHARGE_PAUSE * any(e.kind == "charged" for e in new)
                    + FAINT_PAUSE * any(e.kind == "faint" for e in new))
            ponder(game.mirror.view(0), wait)
    w = battle.winner
    extra = {}
    if hasattr(bot, "asked"):   # pomcp-rt: its actions ready before it was asked, and with all their rounds
        acts = [x for x in bot.asked if x[0] == "act" and x[1] is not None]
        extra = {"rt_acts": len(acts), "rt_foreseen": sum(x[1] > 0 for x in acts),
                 "rt_full": sum(x[2] >= rollouts for x in acts),
                 "rt_answer_max": round(max((x[3] for x in bot.asked if x[0] == "act"), default=0.0), 4)}
    left = [battle.sides[s].left() for s in (0, 1)]
    return {"winner": "tie" if w == pb.DRAW else ("bot" if w == 0 else "them"), "turns": game.k,
            "clock": battle.turn, "left": left, "secs": round(time.monotonic() - t0, 1),
            "decisions": game.decisions, **game.checks, "off_examples": game.off_examples, **extra}


def team_pool(pool: str, gd, pg, repo: Path) -> list:
    if pool == "ours":
        specs = [gd.teams[k].spec for k in gd.team_pool("pvpoke")]
        return [s for s in specs if all(pg.supported(sid) for sid, _, _ in s)]
    listed = json.loads((repo / "data" / "teams.json").read_text())["teams"]
    out = []
    for e in listed:
        spec = tuple((sid, (b := pg.default(sid)).fast.id, tuple(c.id for c in b.charged)) for sid in e["team"])
        if all(sid in gd.species and f in gd.moves and all(c in gd.moves for c in cs) for sid, f, cs in spec):
            out.append(spec)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("repo", type=Path, help="a clone of Solaceonx/pokemon_go (pogo/, data/, runs/)")
    ap.add_argument("--opponent", choices=("planner", "learner", "engine", "engine-live"), default="learner")
    ap.add_argument("--pool", choices=("ours", "theirs"), default="ours")
    ap.add_argument("--pairs", type=int, default=10, help="team pairs; each plays twice, teams swapped")
    ap.add_argument("--bot", default="pomcp-list-both-all:z_switch=2")
    ap.add_argument("--rollouts", type=int, default=96)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--first-pair", type=int, default=0,
                    help="skip the pairs before this one (drawn all the same), to split one seed's pairs over processes")
    ap.add_argument("--their-rules", action="store_true",
                    help="our engine (the bot's search) without the free switch after a charged move or waiting")
    ap.add_argument("--our-moves", action="store_true",
                    help="their game data takes our move numbers where they differ (ours is after the rebalance)")
    ap.add_argument("--paced", action="store_true",
                    help="the arena's real-time waits, for a bot that thinks while the battle waits (pomcp-rt)")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    if args.their_rules:
        Battle.FREE_SWITCH = Battle.WAITING = False
    rules = "theirs" if args.their_rules else "ours"

    repo = args.repo.resolve()
    pogo = load_pogo(repo)
    changed = use_our_moves(pogo, use(FORMAT)) if args.our_moves else []
    pg = pogo.gamedata.GameData()
    if args.our_moves:
        print(f"their data takes our numbers for {len(changed)} moves: {', '.join(sorted(changed))}", flush=True)
    gd = use(FORMAT)
    prior = TeamPrior(gd, top_n=len(gd.ranked))
    listed = [t for t in gd.teams if t.source == "pvpoke"]   # the teams our bot expects you to pick from
    specs = team_pool(args.pool, gd, pg, repo)
    tag = "_their_rules" if args.their_rules else ""
    part = f"_from{args.first_pair}" if args.first_pair else ""
    out_path = args.out or ROOT / "data" / "local" / "vs_pogo" / f"{args.opponent}_{args.pool}{tag}{part}_seed{args.seed}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"{len(specs)} teams in the {args.pool} pool; {args.bot} ({args.rollouts} rollouts) vs their {args.opponent}",
          flush=True)
    rng = random.Random(args.seed)
    score = {"bot": 0, "them": 0, "tie": 0}
    with out_path.open("a") as out:
        for pair in range(args.pairs):
            a, b = rng.sample(range(len(specs)), 2)
            seed = rng.randrange(1 << 30)
            if pair < args.first_pair:
                continue
            for k_ours, k_theirs in ((a, b), (b, a)):
                ours, theirs = specs[k_ours], specs[k_theirs]
                known = [t for t in listed if t.spec != ours]
                r = play(pogo, repo, pg, gd, prior, args.bot, args.opponent, ours, theirs, known, seed, args.rollouts,
                         paced=args.paced)
                r.update({"pair": pair, "pool": args.pool, "opponent": args.opponent, "ours": [s for s, _, _ in ours],
                          "theirs": [s for s, _, _ in theirs], "bot": args.bot, "rollouts": args.rollouts, "seed": seed,
                          "rules": rules, "paced": args.paced, "moves": "ours" if args.our_moves else "theirs"})
                out.write(json.dumps(r) + "\n")
                out.flush()
                score[r["winner"]] += 1
                n = sum(score.values())
                rate = (score["bot"] + score["tie"] / 2) / n
                print(f"game {n}: {r['winner']:4s} {r['turns']:4d} turns {r['secs']:5.1f}s {r['decisions']:3d} decisions"
                      f" off {r['off']} illegal {r['illegal']} waits {r['waits']}"
                      f" | bot {score['bot']}-{score['them']}-{score['tie']}, {rate:.0%}", flush=True)
    n = sum(score.values())
    rate = (score["bot"] + score["tie"] / 2) / n
    print(f"{args.bot} ({args.rollouts} rollouts) vs their {args.opponent}, {args.pool} teams: "
          f"{score['bot']}-{score['them']}-{score['tie']} over {n} games, {rate:.1%} ± {math.sqrt(rate * (1 - rate) / n):.1%}")


if __name__ == "__main__":
    sys.exit(main())
