"""Our bot against the 3v3 policy of github.com/yangxinruo/pogo_battle_sim, in that project's own engine.

That project is a Pokémon GO PvP simulator whose engine follows PvPoke's Battle.js step by step (checked turn
by turn against PvPoke's battles, switching included), with the same turn structure as PvPoke's training mode:
the empty turn after a charged move where either side can switch for free, a replacement turn after a faint,
waiting allowed. Its 3v3 player, `TeamPolicy` (pogo_sim/team_policy.py), is hand-written:
  - moves: its simple rules (bait with the cheaper move while you have a shield);
  - replacement: the bench Pokémon with the best matchup score against your active one (0-1000, by simulating
    the 1v1 with its simple rules);
  - switching: when its matchup scores below 450 and a bench Pokémon scores at least 500 and 100 more, unless it
    is at 25% HP or less;
  - shields: its simple rules, but no shield in a matchup it still loses with the shield while it has a bench.
Like PvPoke's AI it sees everything: both teams, bench included, with HP and energy.

The battle is theirs. Our bot plays side 0 the way it plays a person, as in experiments.vs_pvpoke: a mirror of
the battle in our engine gives it its `View`, each of their events becomes the event our engine would log, and
the mirror then takes their numbers. Their empty turn after a charged move is our pause. One rule of theirs
(PvPoke's) has no counterpart in ours: during the other side's replacement turn the surviving side may switch
for free; our bot never does.

Teams: our PvPoke top teams without a form-changing Pokémon (that engine has none; 23 of our 48). Each pair
plays twice, swapped. That project has no license, so none of it is copied here: clone it and pass its folder.

    git clone --depth 1 https://github.com/yangxinruo/pogo_battle_sim POGO_SIM
    python3 -m experiments.vs_pogo_sim POGO_SIM --pairs 50
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path

from mango_pomdp.gamedata import use
from mango_pomdp.match import make_player
from mango_pomdp.team_prior import TeamPrior

from .arena import FORMAT, LISTED_SHARE
from .vs_pvpoke import TURN_MS, Game

ROOT = Path(__file__).resolve().parents[1]
FORM_CHANGERS = ("mimikyu", "cramorant", "morpeko", "aegislash")


def load_sim(repo: Path):
    """That project's modules, imported from its folder (after ours, so its files never shadow ours)."""
    sys.path.append(str(repo))
    import pogo_sim.battle
    import pogo_sim.combatant
    import pogo_sim.evaluation
    import pogo_sim.gamemaster
    import pogo_sim.policy
    import pogo_sim.team
    import pogo_sim.team_policy
    import pogo_sim.timeline
    return pogo_sim


class OurPolicy:
    """Side 0 of their battle (their Policy protocol): each question goes to our bot through the mirror."""

    def __init__(self, box: list):
        self.box = box

    def decide_action(self, view):
        return self.box[0].decide_action(view)

    def decide_shield(self, view, incoming, damage):
        return self.box[0].decide_shield(incoming)

    def decide_zero_turn_switch(self, view):
        return self.box[0].decide_zero_turn_switch(view)

    def choose_replacement(self, view):
        return self.box[0].choose_replacement(view)


class SimGame(Game):
    """One battle: our bot (side 0) against their TeamPolicy in their engine. The mirror and the translation of
    events are experiments.vs_pvpoke's; the numbers come from their battle object."""

    def __init__(self, gd, bot, ours, theirs, seed: int, sim):
        super().__init__(gd, bot, ours, theirs, seed)
        self.sim, self.battle = sim, None
        self.done_events = 0
        self.turn_start = len(self.mirror.log)
        self.checks.update({"waits": 0, "pause_offers": 0, "pause_switches": 0})

    # Their events, as our engine logs them ---------------------------------------------------------

    def catch_up(self, turn: int) -> None:
        tl, b = self.sim.timeline, self.mirror
        b.turn = turn
        events = self.battle.events
        while self.done_events < len(events):
            e = events[self.done_events]
            self.done_events += 1
            if isinstance(e, tl.DecisionEvent):
                if e.action == "fast":
                    self.started[e.actor] = e.turn
            elif isinstance(e, tl.MoveEvent):
                mon = b.sides[e.actor].mons[e.actor_slot]
                self.translate({"type": "charged" if e.is_charged else "fast", "actor": e.actor,
                                "slot": e.actor_slot, "targetSlot": e.target_slot, "move": e.move_id,
                                "damage": e.damage, "energy": e.energy_after - mon.energy, "shielded": e.shielded})
            elif isinstance(e, tl.SwitchEvent):
                self.translate({"type": "switch", "actor": e.actor, "index": e.to_slot,
                                "replacement": e.kind == "replacement"})
            elif isinstance(e, tl.FaintEvent):
                self.translate({"type": "faint", "actor": e.actor, "index": e.slot})

    def sync_sim(self, turn: int, ticked: bool) -> None:
        """Their numbers for everything. `ticked`: during `turn`, after its cooldowns went down (a prompt);
        otherwise after a turn, before the next one (`turn`) takes its turn off the cooldowns."""
        b, bt = self.mirror, self.battle
        b.turn, b.clock, b.pause, b.tie = turn, bt.elapsed_ms // TURN_MS, (), None
        for s in (0, 1):
            team, side = bt.teams[s], b.sides[s]
            if team.active != side.active:   # a switch no event showed (shouldn't happen)
                self.enter(s, team.active, switch=False)
            side.shields, side.switch_timer = team.shields, math.ceil(team.switch_timer_ms / TURN_MS)
            for mon, c in zip(side.mons, team.members):
                mon.hp, mon.energy, mon.atk_stage, mon.def_stage = c.hp, c.energy, c.atk_stage, c.def_stage
            cooldown = team.active_member.cooldown
            side.busy_until = turn + (cooldown if ticked else max(0, cooldown - 1))
            flying = any(a.kind == "fast" and a.actor == s for a in bt.queue)
            side.fast_due = side.busy_until - 1 if flying and side.busy_until > turn else -1

    def check_sim(self, turn: int) -> None:
        self.checks["turns"] += 1
        for s in (0, 1):
            for mon, c in zip(self.mirror.sides[s].mons, self.battle.teams[s].members):
                if (mon.hp, mon.energy) != (c.hp, c.energy):
                    self.checks["off"] += 1
                    if len(self.off_examples) < 5:
                        self.off_examples.append(f"turn {turn} side {s} {mon.species.id}: ours {mon.hp} hp "
                                                 f"{mon.energy} e, theirs {c.hp} hp {c.energy} e")
                    return

    def advance(self) -> None:
        """A turn went by in their engine: its events become ours, the bot observes them, then the numbers sync."""
        played = self.battle.turn - 1
        self.catch_up(played)
        self.observe(self.mirror.log[self.turn_start:])
        self.check_sim(played)
        self.sync_sim(self.battle.turn, ticked=False)
        self.turn_start = len(self.mirror.log)
        self.before_turn()

    # Their engine asks ------------------------------------------------------------------------

    def decide_action(self, view):
        pol, b = self.sim.policy, self.mirror
        self.catch_up(view.turn)
        self.sync_sim(view.turn, ticked=True)
        b.sides[0].busy_until, b.sides[0].fast_due = b.turn, -1
        kind, arg = self.bot.act(b.view(0))
        self.decisions += 1
        if kind == "charged" and arg < len(view.me.charged_moves) and view.me.energy >= view.me.charged_moves[arg].energy_cost:
            action = pol.ChargedAction(view.me.charged_moves[arg].move_id)
        elif kind == "switch" and view.can_switch and arg in view.my_team.bench_slots():
            action = pol.SwitchAction(arg)
        elif kind == "wait":
            self.checks["waits"] += 1
            action = pol.WaitAction()
        elif kind == "fast":
            action = pol.FastAction()
        else:
            self.checks["illegal"] += 1
            if len(self.off_examples) < 8:
                self.off_examples.append(f"turn {view.turn}: chose {kind} {arg}")
            action = pol.FastAction()
        return pol.Decision(action, "ManGo bot")

    def decide_zero_turn_switch(self, view):
        pol, b = self.sim.policy, self.mirror
        self.catch_up(view.turn)
        self.sync_sim(view.turn, ticked=True)
        if self.battle.replacement_turn:   # no free switch while they replace, in our rules
            return pol.SwitchDecision(None, "ManGo bot: no such switch in its rules")
        b.pause = b._pause_sides()
        if 0 not in b.pause:
            b.pause = ()
            return pol.SwitchDecision(None, "ManGo bot")
        self.checks["pause_offers"] += 1
        kind, arg = self.bot.act(b.view(0))
        b.pause = ()
        self.decisions += 1
        if kind == "switch" and arg in view.my_team.bench_slots():
            self.checks["pause_switches"] += 1
            return pol.SwitchDecision(arg, "ManGo bot")
        return pol.SwitchDecision(None, "ManGo bot")

    def decide_shield(self, incoming):
        pol = self.sim.policy
        self.catch_up(self.battle.turn)
        self.sync_sim(self.battle.turn, ticked=True)
        move = self.gd.moves.get(incoming.move_id)
        shield = bool(self.bot.shield(self.mirror.view(0), move)) if move else True
        return pol.ShieldDecision(shield, "ManGo bot")

    def choose_replacement(self, view):
        pol = self.sim.policy
        self.catch_up(view.turn)
        self.sync_sim(view.turn, ticked=False)
        i = self.bot.replace(self.mirror.view(0))
        bench = view.my_team.bench_slots()
        if i not in bench:
            self.checks["illegal"] += 1
            i = bench[0]
        return pol.Replacement(i, 0, "ManGo bot")


def their_team(sim, gm, spec, side: int):
    builds = [sim.combatant.league_build(gm, sid, 1500, f, tuple(cs)) for sid, f, cs in spec]
    return sim.team.Team(tuple(sim.combatant.make_combatant(gm, b, side) for b in builds), shields=2)


def play(sim, gm, evaluator, gd, prior, bot_name, ours, theirs, listed, seed, rollouts) -> dict:
    bot = make_player(bot_name, gd, prior, seed, rollouts=rollouts, teams=listed, listed_share=LISTED_SHARE)
    box: list = [None]
    game = SimGame(gd, bot, ours, theirs, seed, sim)
    box[0] = game
    them = sim.team_policy.TeamPolicy(sim.team_policy.TeamPolicyConfig(), evaluator)
    battle = sim.battle.Battle((their_team(sim, gm, ours, 0), their_team(sim, gm, theirs, 1)), (OurPolicy(box), them),
                               seed=seed)
    game.battle = battle
    t0 = time.monotonic()
    while not battle.is_over():
        battle.play_turn()
        game.advance()
    r = battle.result()
    return {"winner": "tie" if r.winner is None else ("bot" if r.winner == 0 else "them"), "turns": r.turns,
            "timed_out": r.timed_out, "left": list(r.remaining), "secs": round(time.monotonic() - t0, 1),
            "decisions": game.decisions, **game.checks, "off_examples": game.off_examples}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("repo", type=Path, help="a clone of yangxinruo/pogo_battle_sim")
    ap.add_argument("--pairs", type=int, default=10, help="team pairs; each plays twice, teams swapped")
    ap.add_argument("--bot", default="pomcp-list-both-all:z_switch=2")
    ap.add_argument("--rollouts", type=int, default=96)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    sim = load_sim(args.repo.resolve())
    gm = sim.gamemaster.load_gamemaster(args.repo.resolve() / "data" / "gamemaster.json")
    evaluator = sim.evaluation.MatchupEvaluator()   # shared: its cache is keyed by position only
    gd = use(FORMAT)
    prior = TeamPrior(gd, top_n=len(gd.ranked))
    listed = [t for t in gd.teams if t.source == "pvpoke"]   # the teams our bot expects you to pick from
    specs = [gd.teams[k].spec for k in gd.team_pool("pvpoke")]
    specs = [s for s in specs if not any(sid.startswith(FORM_CHANGERS) for sid, _, _ in s)]
    out_path = args.out or ROOT / "data" / "local" / "vs_pogo_sim" / f"teampolicy_seed{args.seed}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"{len(specs)} teams; {args.bot} ({args.rollouts} rollouts) vs their TeamPolicy", flush=True)
    rng = random.Random(args.seed)
    score = {"bot": 0, "them": 0, "tie": 0}
    with out_path.open("a") as out:
        for pair in range(args.pairs):
            a, b = rng.sample(range(len(specs)), 2)
            seed = rng.randrange(1 << 30)
            for k_ours, k_theirs in ((a, b), (b, a)):
                ours, theirs = specs[k_ours], specs[k_theirs]
                known = [t for t in listed if t.spec != ours]
                r = play(sim, gm, evaluator, gd, prior, args.bot, ours, theirs, known, seed, args.rollouts)
                r.update({"pair": pair, "ours": [s for s, _, _ in ours], "theirs": [s for s, _, _ in theirs],
                          "bot": args.bot, "rollouts": args.rollouts, "seed": seed})
                out.write(json.dumps(r) + "\n")
                out.flush()
                score[r["winner"]] += 1
                n = sum(score.values())
                rate = (score["bot"] + score["tie"] / 2) / n
                print(f"game {n}: {r['winner']:4s} {r['turns']:4d} turns {r['secs']:5.1f}s {r['decisions']:3d} decisions"
                      f" off {r['off']} illegal {r['illegal']} waits {r['waits']} pause switches {r['pause_switches']}/{r['pause_offers']}"
                      f" | bot {score['bot']}-{score['them']}-{score['tie']}, {rate:.0%}", flush=True)
    n = sum(score.values())
    rate = (score["bot"] + score["tie"] / 2) / n
    print(f"{args.bot} ({args.rollouts} rollouts) vs their TeamPolicy: {score['bot']}-{score['them']}-{score['tie']} "
          f"over {n} games, {rate:.1%} ± {math.sqrt(rate * (1 - rate) / n):.1%}")


if __name__ == "__main__":
    sys.exit(main())
