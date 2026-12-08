"""Our bot against PvPoke's Trainer Battle AI, in PvPoke's own engine.

PvPoke (pvpoke.com/train/) lets you battle its AI. Its code is open source (MIT), so this runs that code
unchanged: `experiments/pvpoke_bridge.js` runs PvPoke's Battle.js and TrainingAI.js in Node, the AI on
side 1 at its hardest level (Champion), side 0 played over JSON lines by this file. The battle is
PvPoke's: its damage, its turns, its AI. Our bot plays it the way it plays a person:

  - a mirror of the battle in our engine (`Battle`) gives the bot its `View`, so it sees what a person
    sees (its own team; of theirs, only what has come in and the moves used so far; never their energy);
  - each turn the mirror plays both sides' actual choices, so the bot observes the same events it would
    in our engine, and then takes PvPoke's numbers (HP, energy, shields, stages, timers) so it can't drift.

Each pair of teams plays twice, the teams swapped, so neither side gains from a stronger team.

    node --version     # Node 18 or later
    git clone --depth 1 --filter=blob:none --sparse https://github.com/pvpoke/pvpoke PVPOKE
    (cd PVPOKE && git sparse-checkout set --no-cone '/src/js/**' '/src/data/gamemaster.min.json' '/src/data/training/**')
    python3 -m experiments.vs_pvpoke PVPOKE/src --pairs 50

The bridge (pvpoke_bridge.js, with pvpoke_shims.js: a few browser stand-ins, timers on a virtual clock
so nothing waits, and a seeded Math.random) loads PvPoke's files as they are and reads only local files.
What PvPoke's AI knows that a person wouldn't, at Champion: the other side's exact energy and both of its
charged moves, used or not (TrainingAI.js decideShield; its look-ahead runs on the real Pokémon). Ours
gets only the screen.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import random
import subprocess
import sys
import time
from pathlib import Path

from mango_pomdp.battle import CHARGED, FAST, SWITCH, WAIT, Battle
from mango_pomdp.gamedata import damage, use
from mango_pomdp.match import make_player
from mango_pomdp.team_prior import TeamPrior, build_team

from .arena import FORMAT, LISTED_SHARE

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = Path(__file__).with_name("pvpoke_bridge.js")   # with pvpoke_shims.js
TURN_MS = 500


def to_wire(action) -> str:
    kind, arg = action
    return {"fast": "fast", "wait": "wait"}.get(kind) or (f"charged{arg}" if kind == "charged" else f"switch:{arg}")


def from_wire(text: str):
    if text == "fast":
        return FAST
    if text == "wait":
        return WAIT
    if text.startswith("charged"):
        return CHARGED(int(text[7:]))
    if text.startswith("switch:"):
        return SWITCH(int(text[7:]))
    raise ValueError(f"unknown action {text!r}")


class Bridge:
    """PvPoke's engine in a Node process, one JSON object per line each way."""

    def __init__(self, pvpoke_src: Path):
        self.proc = subprocess.Popen(["node", str(BRIDGE), str(pvpoke_src)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, bufsize=1)

    def send(self, obj) -> None:
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def recv(self) -> dict:
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"the PvPoke bridge stopped (exit code {self.proc.poll()})")
        return json.loads(line)

    def close(self) -> None:
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


def wire_team(spec) -> list[dict]:
    return [{"speciesId": sid, "fastMove": f, "chargedMoves": list(cs)} for sid, f, cs in spec]


def our_form(mon, form_id: str) -> str:
    """PvPoke's form id ("cramorant_gulping", "mimikyu_busted", "morpeko_hangry") as our form name."""
    ability = mon.species.ability
    if ability == "gulp_missile":
        return next((f for f in ("gulping", "gorging") if form_id.endswith(f)), "")
    if ability == "disguise":
        return "busted" if form_id.endswith("busted") else "disguised"
    if ability == "hunger_switch":
        return "hangry" if form_id.endswith("hangry") else ""
    return mon.form


class Game:
    """One battle: our bot (side 0) against PvPoke's AI (side 1) in PvPoke's engine.

    The mirror isn't stepped by our engine: PvPoke's turns differ in ways that don't matter to a player but
    would make two engines drift (energy is spent when a charged move lands, the free switch after a
    charged move takes a turn, no time limit). Instead each PvPoke event becomes the event our engine
    would log, which the bot observes, and the state comes from PvPoke's numbers."""

    def __init__(self, gd, bot, ours, theirs, seed: int):
        self.gd, self.bot = gd, bot
        self.mirror = Battle([build_team(gd, ours), build_team(gd, theirs)], seed=seed)
        self.started = [0, 0]       # the turn each side's current fast move started
        self.decisions = 0
        self.checks = {"turns": 0, "off": 0, "illegal": 0, "dropped": 0}   # how well the mirror follows
        self.off_examples: list[str] = []
        if hasattr(bot, "start"):
            bot.start(0)
        self.observe(self.mirror.log)
        self.before_turn()

    def observe(self, events) -> None:
        if hasattr(self.bot, "observe"):
            self.bot.observe(events)

    def before_turn(self) -> None:
        """The start-of-turn screen, as in `Battle.play`: every turn, not only the ones the bot acts on."""
        if hasattr(self.bot, "before_turn") and not self.mirror.done:
            self.bot.before_turn(self.mirror.view(0))

    # The mirror -----------------------------------------------------------------------------

    def sync(self, state: dict, turn: int, ticked: bool) -> None:
        """PvPoke's numbers for everything: who's in, HP, energy, stages, forms, shields, timers.
        `ticked`: a prompt's state, taken during `turn` after its cooldowns went down; otherwise the
        state after a turn, before the next one (`turn`) takes 500 ms off."""
        b = self.mirror
        b.turn, b.clock, b.pause = turn, 0, ()   # no time limit in PvPoke's training battles
        for s, p in enumerate(state["players"]):
            side = b.sides[s]
            if p["active"] != side.active:   # a switch no event showed (shouldn't happen)
                self.enter(s, p["active"], switch=False)
            side.shields, side.switch_timer = p["shields"], math.ceil(p["switchTimer"] / TURN_MS)
            for mon, m in zip(side.mons, p["team"]):
                form = our_form(mon, m.get("formId") or "")
                if form != mon.form:
                    mon.set_form(form)
                mon.hp, mon.energy, mon.atk_stage, mon.def_stage = m["hp"], m["energy"], m["atkStage"], m["defStage"]
            # PvPoke: a side chooses on the first turn its cooldown is 0, and a fast move lands the turn before.
            cooldown = math.ceil(p["team"][side.active]["cooldown"] / TURN_MS)
            side.busy_until = b.turn + cooldown - (not ticked) if cooldown else b.turn
            flying = any(f["actor"] == s and f["type"] == "fast" for f in state.get("inFlight", []))
            side.fast_due = side.busy_until - 1 if flying and side.busy_until > b.turn else -1

    def enter(self, s: int, i: int, switch: bool) -> None:
        b = self.mirror
        side = b.sides[s]
        side.mon.leave()
        side.active, side.entered = i, b.turn
        b._reveal(s, side.mon.species.id)
        b._event(s, "enter", side.mon.species.id, info={"switch": switch})

    def translate(self, e: dict) -> None:
        """One PvPoke event as our engine logs it, applied to the mirror as it goes."""
        b, kind = self.mirror, e["type"]
        if kind == "switch":
            self.enter(e["actor"], e["index"], switch=not e.get("replacement"))
            return
        if kind == "faint":
            s = e["actor"]
            b._event(s, "faint", b.sides[s].mons[e["index"]].species.id)
            return
        if kind not in ("fast", "charged"):
            return
        s = e["actor"]
        side, foe = b.sides[s], b.sides[1 - s]
        mon, target = side.mons[e["slot"]], foe.mons[e["targetSlot"]]
        move = self.gd.moves.get(e["move"])
        if move is None:   # Cramorant's Gulp Missile comes back as its own move
            b._event(s, "gulp", mon.species.id, None, {"damage": e["damage"], "target": target.species.id,
                                                         "target_hp": target.hp})
            target.hp = max(0, target.hp - e["damage"])
            return
        hp_before, shields_before = target.hp, foe.shields
        if kind == "fast":
            b.seen[s][mon.species.id]["fast"] = mon.fast
            b._event(s, "fast", mon.species.id, mon.fast, {
                "damage": e["damage"], "target": target.species.id, "target_hp": hp_before,
                "target_shields": shields_before, "started": self.started[s]})
        else:
            full = damage(move, mon.species, target.species, mon.atk_stage, target.def_stage)
            worst = max([damage(c, mon.species, target.species, mon.atk_stage, target.def_stage)
                         for c in mon.charged if c.energy <= mon.energy] or [full])
            shown = mon.base_move(move) if move in mon.charged else move
            b.seen[s][mon.species.id]["charged"].add(shown.id)
            mon.thrown += 1
            target.taken += 1
            if e["shielded"]:
                foe.shields -= 1
            side.last_shielded = e["shielded"]
            if shields_before > 0:
                foe.shielded_last = e["shielded"]
            b.last_charged = b.turn
            b._event(s, "charged", mon.species.id, shown, {
                "shielded": e["shielded"], "damage": e["damage"], "full_damage": full, "worst_damage": worst,
                "disguise": bool(e.get("disguise")), "target": target.species.id, "target_hp": hp_before,
                "target_shields": shields_before, "target_form": target.form, "attacker_hp": mon.hp,
                "type": move.type})
        target.hp = max(0, target.hp - e["damage"])
        mon.energy = max(0, mon.energy + e["energy"])

    def advance(self, msg: dict) -> None:
        """A turn went by in PvPoke: its events become ours, the bot observes them, then the numbers sync."""
        b = self.mirror
        b.turn = msg["turn"]
        for a in msg.get("actions", []):
            if a.get("action") == "fast" and not a.get("dropped"):
                self.started[a["actor"]] = b.turn
        start = len(b.log)
        for e in msg["events"]:
            self.translate(e)
        self.observe(b.log[start:])
        self.check(msg)
        self.sync(msg["state"], msg["turn"] + 1, ticked=False)
        self.before_turn()

    def check(self, msg: dict) -> None:
        """Before syncing: do the translated events leave the mirror where PvPoke is?"""
        self.checks["turns"] += 1
        self.checks["dropped"] += sum(1 for a in msg.get("actions", []) if a.get("actor") == 0 and a.get("dropped"))
        for s, p in enumerate(msg["state"]["players"]):
            for mon, m in zip(self.mirror.sides[s].mons, p["team"]):
                if (mon.hp, mon.energy) != (m["hp"], m["energy"]):
                    self.checks["off"] += 1
                    if len(self.off_examples) < 5:
                        self.off_examples.append(f"turn {msg['turn']} side {s} {mon.species.id}: ours "
                                                 f"{mon.hp} hp {mon.energy} e, PvPoke {m['hp']} hp {m['energy']} e")
                    return

    # PvPoke asks ----------------------------------------------------------------------------

    def answer(self, msg: dict) -> dict:
        b, kind = self.mirror, msg["type"]
        self.sync(msg["state"], msg["turn"], ticked=True)
        if kind == "act":
            side = b.sides[0]
            side.busy_until, side.fast_due = b.turn, -1
            if msg.get("switchOnly"):
                # The turn after a charged move: only a switch counts (our engine's free switch in the pause).
                if b.sides[1].mon.hp <= 0 or 0 not in b._pause_sides():
                    return {"action": "wait"}
                b.pause = b._pause_sides()
            action = self.bot.act(b.view(0))
            b.pause = ()
            self.decisions += 1
            text = to_wire(action)
            if text not in msg["legal"]:
                self.checks["illegal"] += 1
                if len(self.off_examples) < 8:
                    self.off_examples.append(f"turn {msg['turn']}: chose {text}, PvPoke allowed {msg['legal']}"
                                             f"{' (switch only)' if msg.get('switchOnly') else ''}")
                text = "wait" if msg.get("switchOnly") or "fast" not in msg["legal"] else "fast"
            return {"action": text}
        if kind == "shield":
            move = self.gd.moves.get(msg["move"])
            return {"shield": bool(self.bot.shield(b.view(0), move)) if move else True}
        if kind == "replace":
            return {"index": self.bot.replace(b.view(0))}
        raise ValueError(f"unexpected message {kind!r}")


def play(bridge: Bridge, gd, prior, bot_name: str, ours, theirs, listed, seed: int, rollouts: int,
         tie_winner: int) -> dict:
    """`tie_winner`: who wins a CMP tie (equal Attack); the training page alternates it each battle."""
    bot = make_player(bot_name, gd, prior, seed, rollouts=rollouts, teams=listed, listed_share=LISTED_SHARE)
    game = Game(gd, bot, ours, theirs, seed)
    bridge.send({"cmd": "new", "seed": seed, "difficulty": 3, "cmpTieWinner": tie_winner,
                 "teams": [wire_team(ours), wire_team(theirs)]})
    t0 = time.monotonic()
    last = None
    while True:
        msg = bridge.recv()
        kind = msg["type"]
        if kind in ("act", "shield", "replace"):
            last = msg
            bridge.send(game.answer(msg))
        elif kind == "error":   # an answer PvPoke wouldn't take: the safest one instead
            print(f"  PvPoke refused an answer to {last['type']}: {msg['message']}", file=sys.stderr)
            bridge.send({"act": {"action": "wait"}, "shield": {"shield": True},
                         "replace": {"index": next(i for i, m in enumerate(last["state"]["players"][0]["team"])
                                                   if m["hp"] > 0)}}[last["type"]])
        elif kind == "turn":
            game.advance(msg)
        elif kind == "end":
            w = msg["winner"]
            return {"winner": {0: "bot", 1: "pvpoke", "tie": "tie"}[w], "turns": msg["state"]["turn"],
                    "secs": round(time.monotonic() - t0, 1), "decisions": game.decisions, **game.checks,
                    "off_examples": game.off_examples}
        elif kind != "start":
            raise ValueError(f"unexpected message {kind!r}")


def pvpoke_moves(gd, pvpoke_src: Path) -> list[str]:
    """Our bot plans with the moves of the game it's playing: where PvPoke's current gamemaster has changed
    a move since our data was made (a rebalance), PvPoke's numbers. Only for these games; the data file
    stays as it is. Returns what changed."""
    gm = json.loads((pvpoke_src / "data" / "gamemaster.min.json").read_text())
    changed = []
    for m in gm["moves"]:
        old = gd.moves.get(m["moveId"])
        if old is None:
            continue
        new = dataclasses.replace(old, power=m["power"], energy=m["energy"], energy_gain=m["energyGain"],
                                  turns=m.get("turns") or max(1, m.get("cooldown", 500) // 500))
        if new != old:
            gd.moves[old.id] = new
            changed.append(f"{old.name} {old.power}/{old.energy or old.energy_gain} -> {new.power}/{new.energy or new.energy_gain}")
    return changed


def presets(gd, pvpoke_src: Path) -> list:
    """The teams PvPoke's AI picks from in training (data/training/teams/mega/1500.json), as team specs,
    leaving out any with a Pokémon or move our data doesn't have."""
    raw = json.loads((pvpoke_src / "data" / "training" / "teams" / "mega" / "1500.json").read_text())["presets"]
    out, seen = [], set()
    for team in raw:
        spec = tuple((p["speciesId"], p["fastMove"], tuple(p["chargedMoves"])) for p in team["pokemon"])
        if spec in seen or not all(s in gd.species and f in gd.moves and all(c in gd.moves for c in cs)
                                   for s, f, cs in spec):
            continue
        seen.add(spec)
        out.append(spec)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("pvpoke_src", type=Path, help="PvPoke's src folder (with js/ and data/)")
    ap.add_argument("--pairs", type=int, default=10, help="team pairs; each plays twice, teams swapped")
    ap.add_argument("--bot", default="pomcp-list-both-all")
    ap.add_argument("--rollouts", type=int, default=48)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--pool", choices=("ours", "presets"), default="ours",
                    help="teams: our 48 PvPoke top teams, or the presets PvPoke's AI picks from in training")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "local" / "vs_pvpoke.jsonl")
    args = ap.parse_args(argv)

    gd = use(FORMAT)
    changed = pvpoke_moves(gd, args.pvpoke_src)
    if changed:
        print(f"PvPoke's moves differ from our data, using PvPoke's: {'; '.join(changed)}", flush=True)
    prior = TeamPrior(gd, top_n=len(gd.ranked))
    listed = [t for t in gd.teams if t.source == "pvpoke"]   # the teams our bot expects you to pick from
    specs = ([gd.teams[k].spec for k in gd.team_pool("pvpoke")] if args.pool == "ours"
             else presets(gd, args.pvpoke_src))
    rng = random.Random(args.seed)
    bridge = Bridge(args.pvpoke_src)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    score = {"bot": 0, "pvpoke": 0, "tie": 0}
    try:
        with args.out.open("a") as out:
            for pair in range(args.pairs):
                a, b = rng.sample(range(len(specs)), 2)
                seed = rng.randrange(1 << 30)
                for k_ours, k_theirs in ((a, b), (b, a)):
                    ours, theirs = specs[k_ours], specs[k_theirs]
                    known = [t for t in listed if t.spec != ours]
                    r = play(bridge, gd, prior, args.bot, ours, theirs, known, seed, args.rollouts,
                             tie_winner=sum(score.values()) % 2)
                    r.update({"pair": pair, "pool": args.pool, "pvpoke_moves": bool(changed), "ours": k_ours, "theirs": k_theirs, "bot": args.bot,
                              "rollouts": args.rollouts, "seed": seed})
                    out.write(json.dumps(r) + "\n")
                    out.flush()
                    score[r["winner"]] += 1
                    n = sum(score.values())
                    rate = (score["bot"] + score["tie"] / 2) / n
                    print(f"game {n}: {r['winner']:6s} turn {r['turns']:4d} {r['secs']:5.1f}s {r['decisions']:3d} decisions"
                          f" | bot {score['bot']}-{score['pvpoke']}-{score['tie']}, {rate:.0%}", flush=True)
    finally:
        bridge.close()
    n = sum(score.values())
    rate = (score["bot"] + score["tie"] / 2) / n
    se = math.sqrt(rate * (1 - rate) / n)
    print(f"{args.bot} ({args.rollouts} rollouts) vs PvPoke's Champion AI: {score['bot']}-{score['pvpoke']}-{score['tie']}"
          f" over {n} games, {rate:.1%} ± {se:.1%}")


if __name__ == "__main__":
    sys.exit(main())
