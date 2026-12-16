"""cd POMDP && python3 -m unittest discover tests"""
import csv
import dataclasses
import math
import random
import unittest

from mango_pomdp.battle import CHARGED, FAST, SWITCH, SWITCH_TURNS, WAIT, Battle, Mon
from mango_pomdp.belief import Belief
from mango_pomdp.duel import ATK, HP, CDuel, Duel, DuelPlayer, Fighter, _library, play_out, solve_matrix
from mango_pomdp import gamedata
from mango_pomdp.gamedata import IMMUNE, SE, damage, effectiveness, load
from mango_pomdp.match import make_player, play
from mango_pomdp.policies import Heuristic
from mango_pomdp.team_prior import TeamPrior, build_team

gd = load()
prior = TeamPrior(gd)


def mon(sid, fast=None, charged=None):
    f, cs = gd.recommended(sid)
    return Mon(gd.species[sid], gd.moves[fast] if fast else f, tuple(gd.moves[c] for c in charged) if charged else cs)


class Scripted:
    """Plays a list of actions, then fast moves. Always shields if `shields`."""

    def __init__(self, actions=(), shields=False):
        self.actions, self.shields = list(actions), shields

    def act(self, view):
        return self.actions.pop(0) if self.actions else FAST

    def shield(self, view, move):
        return self.shields

    def replace(self, view):
        return view.me.bench()[0]


class GameDataTests(unittest.TestCase):
    def test_using_data(self):
        # load() gives a caller's own GameData inside the block, the format's own outside, and a named
        # format either way.
        mine = gamedata.GameData(gamedata.DATA_DIR / "great_league.json")
        mine.moves["COUNTER"] = dataclasses.replace(mine.moves["COUNTER"], power=99)
        with gamedata.using_data(mine) as d:
            self.assertIs(d, mine)
            self.assertIs(load(), mine)
            self.assertEqual(load().moves["COUNTER"].power, 99)
            self.assertIsNot(load("great_league"), mine)
        self.assertIsNot(load(), mine)
        self.assertNotEqual(load().moves["COUNTER"].power, 99)

    def test_type_chart(self):
        self.assertEqual(effectiveness("ground", ("flying",)), IMMUNE)
        self.assertAlmostEqual(effectiveness("ice", ("dragon", "flying")), SE * SE)
        self.assertEqual(effectiveness("fighting", ("ghost",)), IMMUNE)

    def test_damage_formula(self):
        # floor(power × STAB × atk/def × eff × 0.5 × 1.3) + 1
        a, d = gd.species["medicham"], gd.species["azumarill"]
        counter = gd.moves["COUNTER"]
        expected = int(counter.power * 1.2 * a.atk / d.def_ * 0.625 * 0.5 * 1.3) + 1
        self.assertEqual(damage(counter, a, d), expected)


class BattleTests(unittest.TestCase):
    def test_fast_move_lands_on_its_last_turn(self):
        b = Battle([[mon("medicham")], [mon("azumarill")]], seed=0)
        turns = b.sides[0].mon.fast.turns
        hp = b.sides[1].mon.hp
        for _ in range(turns - 1):
            b.step([Scripted(), Scripted()])
        if turns > 1:
            self.assertEqual(b.sides[1].mon.hp, hp)
        b.step([Scripted(), Scripted()])
        self.assertLess(b.sides[1].mon.hp, hp)
        self.assertEqual(b.sides[0].mon.energy, b.sides[0].mon.fast.energy_gain)

    def test_energy_caps_at_100(self):
        b = Battle([[mon("medicham")], [mon("azumarill")]], seed=0)
        b.sides[0].mon.energy = 99
        b.sides[1].mon.hp = 10_000
        for _ in range(10):
            b.step([Scripted(), Scripted()])
        self.assertEqual(b.sides[0].mon.energy, 100)

    def test_shield_takes_one_damage(self):
        b = Battle([[mon("medicham")], [mon("azumarill")]], seed=0)
        b.sides[0].mon.energy = 100
        hp = b.sides[1].mon.hp
        b.step([Scripted([CHARGED(0)]), Scripted(shields=True)])
        self.assertEqual(b.sides[1].shields, 1)
        self.assertEqual(hp - b.sides[1].mon.hp, 1)

    def test_charged_move_interrupts_fast_moves_and_resets_cooldowns(self):
        # PvPoke's fast move registration guide: Incinerate (5 turns) used on turn 0 would hit on
        # turn 4, but a charged move on turn 1 makes it register on turn 1, and Talonflame acts
        # again on turn 2 (3 "free" turns).
        b = Battle([[mon("registeel")], [mon("azumarill", fast="INCINERATE")]], seed=0)   # Lock-On: 1 turn
        b.sides[0].mon.energy = 100
        hp = b.sides[0].mon.hp
        incinerate = b.sides[1].mon.fast
        b.step([Scripted(), Scripted()])
        self.assertEqual(b.sides[1].busy_until, 5)
        hp_after_turn0 = b.sides[0].mon.hp
        self.assertEqual(hp_after_turn0, hp)    # nothing registered yet
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertEqual(b.sides[1].mon.energy, incinerate.energy_gain)
        self.assertLess(b.sides[0].mon.hp, hp)
        self.assertEqual((b.sides[0].busy_until, b.sides[1].busy_until), (2, 2))
        self.assertEqual(b.view(0).legal_actions()[0], FAST)   # no dead turn after a charged move

    def test_cmp_higher_attack_goes_first_and_can_ko(self):
        fast_hitter, slow = mon("medicham"), mon("azumarill")
        self.assertGreater(fast_hitter.species.atk, slow.species.atk)
        fast_hitter.energy = slow.energy = 100
        slow.hp = 1
        b = Battle([[slow], [fast_hitter]], seed=0)
        b.step([Scripted([CHARGED(0)]), Scripted([CHARGED(0)])])
        self.assertTrue(b.done)
        self.assertEqual(b.winner, 1)
        self.assertEqual(sum(e.kind == "charged" for e in b.log), 1)

    def test_between_equal_hits_the_default_throws_the_cheaper(self):
        # Altaria's Sky Attack (50 energy, Flying from a Flying type) does what Flamethrower (55)
        # does to Hippowdon. A hit not worth a shield, with a shield up: every style hits hardest
        # (the shielder throws its cheapest), and the hardest of two equal hits is the cheaper.
        alt, hip = mon("altaria", "DRAGON_BREATH", ["FLAMETHROWER", "SKY_ATTACK"]), mon("hippowdon")
        flame, sky = alt.charged
        self.assertEqual(damage(flame, alt.species, hip.species, 0, 0), damage(sky, alt.species, hip.species, 0, 0))
        self.assertGreater(flame.energy, sky.energy)
        b = Battle([[hip], [alt]], seed=0)
        alt.energy = 56
        for style in ("baiter", "nuker", "shielder"):
            self.assertEqual(Heuristic(style, eps=0.0).act(b.view(1)), CHARGED(1), style)
        # The searches never consider Flamethrower there at all.
        from mango_pomdp.policies import undominated
        legal = b.view(1).legal_actions()
        self.assertIn(CHARGED(0), legal)
        self.assertEqual(undominated(b.view(1), legal), [a for a in legal if a != CHARGED(0)])
        hip.hp = 5   # both knock it out: the cheaper still
        self.assertNotIn(CHARGED(0), undominated(b.view(1), legal))
        # Moonblast does the same to Hippowdon for 50, and may lower its Attack: Flamethrower loses to it too.
        hip.hp = hip.max_hp
        alt.charged = (flame, gd.moves["MOONBLAST"])
        moon = alt.charged[1]
        self.assertGreater(moon.buff_chance, 0)
        self.assertEqual(damage(moon, alt.species, hip.species, 0, 0), damage(flame, alt.species, hip.species, 0, 0))
        self.assertEqual(Heuristic("baiter", eps=0.0).act(b.view(1)), CHARGED(1))
        self.assertEqual(undominated(b.view(1), legal), [a for a in legal if a != CHARGED(0)])
        # Moonblast against Sky Attack: the same cost and damage, plus its chance. Moonblast stays, Sky Attack goes.
        alt.charged = (moon, sky)
        self.assertEqual(undominated(b.view(1), legal), [a for a in legal if a != CHARGED(1)])
        # And a move that lowers its own stats never beats one that doesn't, however cheap.
        from mango_pomdp.policies import _effects_as_good
        self.assertFalse(_effects_as_good(gd.moves["SUPER_POWER"], flame))

    def test_cmp_goes_by_attack_before_the_shadow_bonus_and_buffs(self):
        # Cramorant has more Attack than Quagsire. Shadow Quagsire's 1.2x bonus counts for damage, not CMP.
        cram, quag = mon("cramorant"), mon("quagsire_shadow")
        self.assertGreater(quag.species.atk, cram.species.atk)
        b = Battle([[cram], [quag]], seed=0)
        self.assertTrue(b.wins_cmp(0))
        quag.atk_stage, cram.atk_stage = 4, -4   # nor do buffs
        self.assertTrue(b.wins_cmp(0))
        cram.energy = quag.energy = 100
        b.step([Scripted([CHARGED(0)]), Scripted([CHARGED(0)])])
        first = next(e for e in b.log if e.kind == "charged")
        self.assertEqual((first.side, first.info["cmp"], first.info["cmp_by"]), (0, "first", "attack"))
        # A shadow against its regular form: the same Attack stat, so a coin flip.
        b = Battle([[mon("quagsire")], [mon("quagsire_shadow")]], seed=0)
        self.assertFalse(b.wins_cmp(0) or b.wins_cmp(1))
        for side in b.sides:
            side.mon.energy = 100
        b.step([Scripted([CHARGED(0)]), Scripted([CHARGED(0)])])
        self.assertEqual(next(e for e in b.log if e.kind == "charged").info["cmp_by"], "coin flip")

    def test_switch_timer(self):
        b = Battle([[mon("medicham"), mon("azumarill"), mon("registeel")], [mon("swampert")]], seed=0)
        b.step([Scripted([SWITCH(1)]), Scripted()])
        self.assertEqual(b.sides[0].active, 1)
        self.assertEqual(b.sides[0].switch_timer, SWITCH_TURNS - 1)
        self.assertFalse(b.view(0).can_switch)

    def test_waiting_stays_free_and_a_switch_catches_the_throw(self):
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill")]], seed=0)
        b.sides[1].mon.energy = 100
        b.step([Scripted([WAIT]), Scripted([WAIT])])
        self.assertEqual((b.sides[0].mon.energy, b.sides[0].busy_until), (0, 1))   # idle, free next turn
        registeel = b.sides[0].mons[1]
        hp = registeel.hp
        b.step([Scripted([SWITCH(1)]), Scripted([CHARGED(0)])])   # switch the turn they throw
        hit = next(e for e in b.log if e.kind == "charged")
        self.assertEqual(hit.info["target"], "registeel")
        self.assertLess(registeel.hp, hp)

    def test_a_switch_costs_a_turn_except_in_the_pause_after_a_charged_move(self):
        # Mid-matchup: Azumarill comes in and does nothing until next turn.
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert")]], seed=0)
        b.turn = 10
        b.step([Scripted([SWITCH(1)]), Scripted()])
        self.assertEqual((b.sides[0].mon.species.id, b.sides[0].busy_until, b.sides[0].fast_due), ("azumarill", 11, -1))
        # After a charged move the game pauses: a free switch, and Azumarill plays the next turn.
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert")]], seed=0)
        b.sides[1].mon.energy = 100
        b.step([Scripted(), Scripted([CHARGED(0)])])          # turn 0: Swampert throws
        self.assertEqual((b.turn, b.pause), (1, (0,)))        # Swampert has no one behind it to switch to
        self.assertEqual(b.view(0).legal_actions(), [SWITCH(1), WAIT])
        self.assertFalse(b.view(1).pause)
        b.step([Scripted([SWITCH(1)]), Scripted()])           # the pause: no time goes by
        self.assertEqual((b.turn, b.pause, b.sides[0].mon.species.id, b.sides[0].busy_until), (1, (), "azumarill", 1))
        self.assertEqual(b.sides[0].switch_timer, SWITCH_TURNS)
        self.assertTrue(b.log[-1].info["free"])
        b.step([Scripted(), Scripted()])                      # turn 1: Azumarill starts its fast move
        self.assertEqual(b.sides[0].busy_until, 1 + b.sides[0].mon.fast.turns)
        # Staying in during the pause, then switching on the turn after: that costs the turn.
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert")]], seed=0)
        b.sides[1].mon.energy = 100
        b.step([Scripted(), Scripted([CHARGED(0)])])
        b.step([Scripted([FAST]), Scripted()])                # anything but a switch stays in
        self.assertEqual((b.turn, b.sides[0].mon.species.id), (1, "medicham"))
        b.step([Scripted([SWITCH(1)]), Scripted()])           # turn 1
        self.assertEqual((b.sides[0].mon.species.id, b.sides[0].busy_until), ("azumarill", 2))

    def test_the_pause_comes_after_every_charged_move_and_both_choose_at_once(self):
        seen = []

        class Watcher(Scripted):
            def act(self, view):
                if view.pause:
                    seen.append(view.foe_species.id)
                return super().act(view)

        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert"), mon("registeel")]], seed=0)
        b.sides[0].mon.energy = 100
        b.step([Scripted([CHARGED(0)]), Scripted(shields=True)])   # shielded: the game pauses all the same
        self.assertEqual(b.pause, (0, 1))
        b.step([Scripted([SWITCH(1)]), Watcher([SWITCH(1)])])
        self.assertEqual(seen, ["medicham"])                  # chose without seeing your switch
        self.assertEqual((b.sides[0].mon.species.id, b.sides[1].mon.species.id), ("azumarill", "registeel"))
        seen.clear()
        b.step([Scripted(), Watcher()])                       # the next turn: both see who's in
        self.assertEqual(b.turn, 2)
        # No pause for a side with its switch timer running.
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert"), mon("registeel")]], seed=0)
        b.sides[0].mon.energy = 100
        b.sides[0].switch_timer = 30
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertEqual(b.pause, (1,))
        # No pause at all after a faint, for either side: the next turn starts with the replacement in.
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert"), mon("registeel")]], seed=0)
        b.sides[0].mon.energy, b.sides[1].mon.hp = 100, 1
        b.step([Scripted([CHARGED(0)]), Scripted()])          # knocks Swampert out
        self.assertEqual((b.sides[1].mon.species.id, b.pause, b.turn), ("registeel", (), 1))
        self.assertEqual(b.view(0).legal_actions()[0], FAST)

    def test_rules_without_the_free_switch_or_waiting(self):
        # experiments.vs_pogo's --their-rules: no pause after a charged move, and a wait is a fast move.
        try:
            Battle.FREE_SWITCH = Battle.WAITING = False
            b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert"), mon("registeel")]], seed=0)
            b.sides[0].mon.energy = 100
            b.step([Scripted([CHARGED(0)]), Scripted()])
            self.assertEqual((b.turn, b.pause), (1, ()))
            self.assertNotIn(WAIT, b.view(0).legal_actions())
            b.step([Scripted([WAIT]), Scripted()])
            medicham = b.sides[0]
            self.assertEqual((medicham.busy_until, medicham.fast_due), (1 + medicham.mon.fast.turns, medicham.mon.fast.turns))
        finally:
            Battle.FREE_SWITCH = Battle.WAITING = True
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert"), mon("registeel")]], seed=0)
        b.sides[0].mon.energy = 100
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertEqual(b.pause, (0, 1))
        self.assertIn(WAIT, b.view(0).legal_actions())

    def test_planner_shields_against_a_pokemon_that_just_switched_in_free(self):
        # Swampert throws; in the pause the opponent switches to Azumarill, which throws at once:
        # the planner decides on a shield against it.
        from mango_pomdp.planner import Planner
        b = Battle([[mon("registeel")], [mon("swampert"), mon("azumarill")]], seed=0)
        b.sides[1].mons[0].energy = b.sides[1].mons[1].energy = 100
        p = Planner(gd, prior, rollouts=2, seed=1)
        p.start(0)
        p.observe(b.log)
        foe = Scripted([CHARGED(0), SWITCH(1), CHARGED(0)])
        for _ in range(3):
            start = len(b.log)
            b.step([p, foe])
            p.observe(b.log[start:])
        self.assertEqual(b.sides[1].mon.species.id, "azumarill")
        self.assertEqual(sum(e.kind == "charged" and e.side == 1 for e in b.log), 2)

    def test_shields_are_blind_a_baiter_shields_the_bait_when_the_big_move_was_affordable(self):
        # Swampert's Hydro Cannon (40 energy) does 41 to Registeel, under 40% of its 129 HP; its
        # Earthquake (65) does 97. Not knowing which is coming, a baiter shields the Hydro Cannon only
        # when Swampert could have afforded the Earthquake.
        baiter = Heuristic("baiter", eps=0)
        for had, shields in ((65, True), (64, False)):
            b = Battle([[mon("registeel")], [mon("swampert")]], seed=0)
            hydro = b.sides[1].mon.charged[0]
            b.sides[1].mon.energy = had - hydro.energy   # it has paid for the throw when you're asked
            self.assertEqual(baiter.shield(b.view(0), hydro), shields, had)
        # The charged event says what a blind defender weighs: the hardest hit it could have thrown.
        b = Battle([[mon("registeel")], [mon("swampert")]], seed=0)
        b.sides[1].mon.energy = 70
        b.step([Scripted(), Scripted([CHARGED(0)])])
        e = next(e for e in b.log if e.kind == "charged")
        self.assertEqual((e.info["full_damage"], e.info["worst_damage"]), (41, 97))

    def test_every_planner_shields_blind(self):
        # The same randomness gives the same shield call, whichever move is really coming.
        from mango_pomdp.match import make_player
        from mango_pomdp.opponent_model import default_model
        names = ["planner-list", "planner-list-mirror-20", "equilibrium-list", "pomcp-list-both"]
        if default_model() is not None:   # fitted on your local recordings; a fresh clone has none
            names.append("pomcp-list-mixed")
        for name in names:
            b = Battle([[mon("registeel"), mon("medicham")], [mon("swampert"), mon("azumarill")]], seed=0)
            bot = make_player(name, gd, prior, 1, rollouts=6, teams=[])
            bot.start(0)
            bot.observe(b.log)
            swampert = b.sides[1].mon
            swampert.energy = 100
            bot.belief.counter.energy[swampert.species.id] = 100
            calls = []
            for move in swampert.charged:
                state = bot.rng.getstate()
                calls.append(bot.shield(b.view(0), move))
                bot.rng.setstate(state)
            self.assertEqual(len(set(calls)), 1, name)

    def test_every_bot_picks_a_switch_or_stays_in_the_pause(self):
        from mango_pomdp.match import make_player
        for name in ("planner-list-mirror-20", "pomcp-list-both", "pomcp-list-both-all", "equilibrium-list", "baiter", "random"):
            b = Battle([[mon("medicham"), mon("azumarill"), mon("registeel")], [mon("swampert"), mon("altaria")]], seed=0)
            bot = make_player(name, gd, prior, 1, rollouts=4, teams=[])
            if hasattr(bot, "start"):
                bot.start(0)
                bot.observe(b.log)
            b.sides[1].mon.energy = 100
            b.step([Scripted(), Scripted([CHARGED(0)])])
            if hasattr(bot, "observe"):
                bot.observe(b.log[2:])
            self.assertTrue(b.view(0).pause)
            self.assertIn(bot.act(b.view(0)), [SWITCH(1), SWITCH(2), WAIT], name)

    def test_choices_are_simultaneous(self):
        # Side 1 decides turn 0 without seeing side 0's switch on that same turn.
        seen = []

        class Watcher(Scripted):
            def act(self, view):
                seen.append(view.foe_species.id)
                return FAST

        b = Battle([[mon("medicham"), mon("azumarill")], [mon("swampert")]], seed=0)
        b.step([Scripted([SWITCH(1)]), Watcher()])
        self.assertEqual(seen, ["medicham"])
        self.assertEqual(b.sides[0].mon.species.id, "azumarill")

    def test_battles_finish_and_are_reproducible(self):
        rng = random.Random(3)
        teams = [prior.sample_team(rng), prior.sample_team(rng)]
        results = {play(gd, teams, [Heuristic("baiter", seed=1), Heuristic("nuker", seed=2)], seed=9).turn
                   for _ in range(2)}
        self.assertEqual(len(results), 1)


class PriorTests(unittest.TestCase):
    def test_no_duplicate_species_and_moves_are_legal(self):
        rng = random.Random(0)
        for _ in range(50):
            team = prior.sample_team(rng)
            self.assertEqual(len({gd.species[s].dex for s, _, _ in team}), 3)
            for sid, f, cs in team:
                self.assertIn(f, dict(gd.species[sid].fast_usage))
                self.assertEqual(len(set(cs)), len(cs))

    def test_structure_prefers_balanced_teams(self):
        # Three Pokémon that all fear Grass score worse than a team with nothing in common.
        weakness_only = TeamPrior(gd, counter_weight=0)
        lopsided = [gd.species[s] for s in ("azumarill", "quagsire", "swampert")]
        mixed = [gd.species[s] for s in ("azumarill", "registeel", "medicham")]
        self.assertGreater(weakness_only.synergy_penalty(lopsided), weakness_only.synergy_penalty(mixed))

    def test_common_counters_cost_less_than_rare_ones(self):
        self.assertLess(prior.rarity["mimikyu"], max(prior.rarity.values()))


class BeliefTests(unittest.TestCase):
    def test_counted_energy_matches_true_energy_and_reveals_hold(self):
        rng = random.Random(11)
        teams = [prior.sample_team(rng), prior.sample_team(rng)]
        battle = Battle([build_team(gd, teams[0]), build_team(gd, teams[1])], seed=4)
        belief = Belief(gd, prior, me=0, n=100, seed=1)
        belief.observe(battle.log)
        ctrls = [Heuristic("baiter", seed=1), Heuristic("shielder", seed=2)]
        while not battle.done:
            start = len(battle.log)
            battle.step(ctrls)
            belief.observe(battle.log[start:])
            for m in battle.sides[1].mons:
                if m.species.id in belief.revealed:
                    self.assertEqual(belief.counter.energy[m.species.id], m.energy, m.species.id)
            for p in belief.particles:
                self.assertTrue(set(belief.revealed) <= set(p.team))
                for sid, r in belief.revealed.items():
                    if r["fast"]:
                        self.assertEqual(p.moves[sid][0], r["fast"])
                    self.assertTrue(r["charged"] <= set(p.moves[sid][1]))

    def test_style_posterior_finds_a_shielder(self):
        rng = random.Random(2)
        hits = 0
        for g in range(6):
            teams = [prior.sample_team(rng), prior.sample_team(rng)]
            battle = Battle([build_team(gd, teams[0]), build_team(gd, teams[1])], seed=g)
            belief = Belief(gd, prior, me=0, n=200, seed=g)
            belief.observe(battle.log)
            battle.play([Heuristic("nuker", seed=g), Heuristic("shielder", seed=g + 1)], [belief])
            post = belief.style_posterior()
            hits += max(post, key=post.get) == "shielder"
        self.assertGreaterEqual(hits, 4)


class PlannerTests(unittest.TestCase):
    def test_free_switches_in_the_pause_are_candidates_mid_matchup(self):
        from mango_pomdp.planner import Planner
        b = Battle([[mon("medicham"), mon("azumarill"), mon("registeel")], [mon("swampert")]], seed=0)
        b.turn = 30   # well into the matchup
        view = b.view(0)
        for switch_at, in_pause, later in (("start", False, False), ("zero-turn", True, False),
                                           ("catch", True, False), ("any", True, True)):
            p = Planner(gd, prior, switch_at=switch_at)
            b.pause = (0,)   # the pause after a charged move
            self.assertEqual(p.may_switch(view), in_pause, switch_at)
            b.pause = ()
            self.assertEqual(p.may_switch(view), later, switch_at)
        b.sides[0].switch_timer = 10
        self.assertFalse(Planner(gd, prior, switch_at="any").may_switch(view))   # the timer still rules

    def test_switches_have_their_own_bar(self):
        from mango_pomdp.planner import Planner
        self.assertEqual(Planner(gd, prior).z_switch, 1.0)   # by default the same bar as the rest
        self.assertEqual(make_player("pomcp-list-both-all:z_switch=2", gd, prior, 1, rollouts=2, teams=[]).z_switch, 2.0)
        b = Battle([[mon("medicham"), mon("azumarill"), mon("registeel")], [mon("swampert"), mon("altaria")]], seed=0)
        p = Planner(gd, prior, rollouts=2, z_switch=2.5, seed=1)
        p.start(0)
        p.observe(b.log)
        bars = []

        def best(view, cands, apply, default, first=False, incoming=None, zs=None):
            bars.append(dict(zip(cands, zs)))
            return cands[default]

        p._best = best
        b.pause = (0,)   # the pause after a charged move: switch free, or stay
        p.pause_choice(b.view(0))
        self.assertEqual(bars[-1], {SWITCH(1): 2.5, SWITCH(2): 2.5, WAIT: 1.0})
        b.pause = ()
        p.act(b.view(0))   # turn 0, a new matchup: switches weighed, and staying idle at the usual higher bar
        bar = bars[-1]
        self.assertEqual((bar[SWITCH(1)], bar[SWITCH(2)], bar[WAIT]), (2.5, 2.5, 3.0))
        self.assertTrue(all(z == 1.0 for c, z in bar.items() if c[0] in ("fast", "charged", "farm")))

    def test_good_timing_holds_a_throw_until_their_fast_move_lands(self):
        from mango_pomdp.policies import Timed
        # Psycho Cut: 2 turns. Their Incinerate: 5 turns, already under way.
        b = Battle([[mon("medicham")], [mon("azumarill", fast="INCINERATE")]], seed=0)
        b.sides[0].mon.energy = 100
        timed = Timed(Heuristic("baiter", eps=0))
        foe = b.sides[1]
        for busy, lands, expected in ((2, 1, WAIT), (3, 2, FAST), (1, 0, "charged")):
            foe.busy_until, foe.fast_due = busy, lands
            a = timed.act(b.view(0))
            self.assertEqual(a[0] if expected == "charged" else a, expected, (busy, lands))

    def test_every_free_turn_weighs_every_legal_action(self):
        from mango_pomdp.planner import Planner
        b = Battle([[mon("medicham"), mon("azumarill"), mon("registeel")], [mon("swampert")]], seed=0)
        b.turn = 30   # mid-matchup, not a 0-turn moment
        p = Planner(gd, prior, rollouts=2, seed=1)
        p.start(0)
        p.observe(b.log)
        seen = {}
        p._best = lambda view, c, *a, zs=None, **k: seen.update(zip(c, zs)) or c[0]
        p.act(b.view(0))
        self.assertTrue({FAST, WAIT, SWITCH(1), SWITCH(2)} <= set(seen))
        self.assertEqual((seen[FAST], seen[WAIT], seen[SWITCH(1)]), (p.z, p.z_extra, p.z_extra))

    def test_turns_to_throw_reads_energy_cooldown_and_style(self):
        from mango_pomdp.planner import turns_to_throw
        b = Battle([[mon("medicham")], [mon("azumarill")]], seed=0)   # Azumarill: Bubble, 3 turns
        azu = b.sides[1].mon
        azu.energy = max(c.energy for c in azu.charged)   # both moves affordable, so a bait is credible
        self.assertEqual(turns_to_throw(b, 1, "baiter"), 0)            # free, and baits now
        b.sides[1].busy_until, b.sides[1].fast_due = 2, 1               # mid Bubble: free on turn 2
        self.assertEqual(turns_to_throw(b, 1, "baiter"), 2)
        azu.energy = 0
        self.assertIsNone(turns_to_throw(b, 1, "baiter"))               # one Bubble won't get there

    def test_a_mirror_opponent_plays_like_the_planners_own_default(self):
        from mango_pomdp.planner import Planner, _Catcher, _Farmer
        from mango_pomdp.policies import ThrowContext, Timed, throw_probs
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0)
        p = Planner(gd, prior, rollouts=2, styles=("mirror",), seed=1)
        p.start(0)
        self.assertIsInstance(p._theirs(5, "mirror", b), _Farmer)   # farms down when that's plainly right
        theirs = p._their_policy(5, "mirror", b)
        self.assertIsInstance(theirs, _Catcher)            # it catches, like ours
        self.assertIsInstance(theirs.base, Timed)           # and times its throws
        self.assertEqual(theirs.base.base.style, "baiter")  # with the baiter's throws and shields
        self.assertEqual(theirs.side, 1)
        azu, med = b.sides[1].mon, b.sides[0].mon
        ctx = ThrowContext(azu.species, azu.charged, 100, 0, med.species, med.hp, 0, 2)
        self.assertEqual(throw_probs("mirror", ctx, 0.1), throw_probs("baiter", ctx, 0.1))   # as the belief reads it
        self.assertEqual(set(p.belief.style_posterior()), {"mirror"})

    def test_rollouts_farm_down_a_pokemon_that_cant_throw_in_time(self):
        # Your Thievul against the bot's Fearow at 34 HP, no shields, no energy: Sucker Punch finishes
        # it before it can afford Drill Peck, so throwing Night Slash would only waste the energy.
        from mango_pomdp.planner import _Farmer
        from mango_pomdp.policies import Heuristic
        b = Battle([[mega_mon("thievul", "SUCKER_PUNCH", "NIGHT_SLASH", "ICY_WIND"),
                     mega_mon("jumpluff", "FAIRY_WIND", "ENERGY_BALL", "ACROBATICS")],
                    [mega_mon("fearow", "PECK", "DRILL_RUN", "FLY"), mega_mon("quagsire", "MUD_SHOT", "AQUA_TAIL", "STONE_EDGE")]],
                   seed=0, shields=0)
        thievul, fearow = b.sides[0].mon, b.sides[1].mon
        thievul.energy, fearow.hp, fearow.energy = 40, 34, 0
        base = Heuristic("baiter", eps=0.0)
        self.assertEqual(base.act(b.view(0))[0], "charged")   # the baiter alone throws to finish it
        farmer = _Farmer(base, b, 0)
        self.assertEqual(farmer.act(b.view(0)), FAST)
        fearow.energy = 100                                     # but if it can throw first, finish it now
        self.assertEqual(farmer.act(b.view(0))[0], "charged")
        fearow.energy = 0
        b.sides[1].mons[1].hp = 0                               # their last Pokémon: energy is no use after
        self.assertEqual(farmer.act(b.view(0))[0], "charged")

    def test_the_game_solver_finds_the_equilibrium(self):
        from mango_pomdp.duel import solve_matrix
        from mango_pomdp.equilibrium import solve_game
        x, y, v = solve_game([[0, -1, 1], [1, 0, -1], [-1, 1, 0]])   # rock, paper, scissors
        self.assertAlmostEqual(v, 0.0)
        for p in x + y:
            self.assertAlmostEqual(p, 1 / 3)
        rng = random.Random(0)
        for _ in range(200):
            n, m = rng.randint(1, 6), rng.randint(1, 6)
            M = [[rng.uniform(-1, 1) for _ in range(m)] for _ in range(n)]
            x, y, v = solve_game(M)
            self.assertAlmostEqual(min(sum(x[i] * M[i][j] for i in range(n)) for j in range(m)), v)   # x guarantees v
            self.assertAlmostEqual(max(sum(y[j] * M[i][j] for j in range(m)) for i in range(n)), v)   # y holds it to v
            if n <= 3 and m <= 3:
                self.assertAlmostEqual(v, solve_matrix(M)[2])

    def test_the_equilibrium_bot_shields_without_knowing_the_move(self):
        from mango_pomdp.equilibrium import Equilibrium
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0)
        bot = Equilibrium(gd, prior, rollouts=3, seed=1)
        bot.start(0)
        bot.observe(b.log)
        azu = b.sides[1].mon
        azu.energy = 100
        bot.belief.counter.energy[azu.species.id] = 100
        decisions = []
        for move in azu.charged:   # whichever move is really coming, the same randomness gives the same call
            state = bot.rng.getstate()
            decisions.append(bot.shield(b.view(0), move))
            bot.rng.setstate(state)
        self.assertEqual(len(set(decisions)), 1)
        self.assertEqual(set(bot.belief.style_posterior()), {"none"})   # no guess at how you play
        self.assertIn(bot.act(b.view(0)), b.view(0).legal_actions())

    def test_holding_a_knockout_for_extra_farm_counts_cmp(self):
        # Medicham can knock out Registeel now. Holding (one more fast move) is right as long as it's
        # free to throw by the first turn Registeel could throw; on that turn itself only if it wins
        # CMP, since both throwing at once, the higher attack goes first. (Lock-On is a 1-turn move,
        # so its energy sets that turn exactly.)
        from mango_pomdp.planner import _Holder, first_throw
        from mango_pomdp.policies import Heuristic
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("registeel"), mon("swampert")]], seed=0, shields=0)
        med, azu = b.sides[0].mon, b.sides[1].mon
        med.energy, azu.hp = max(c.energy for c in med.charged), 1
        b.sides[1].switch_timer = 90
        move = med.charged[0]
        ready = b.turn + med.fast.turns
        holder = _Holder(Heuristic("baiter", eps=0.0), b, 0)
        self.assertEqual(Heuristic("baiter", eps=0.0).act(b.view(0))[0], "charged")   # it would throw now

        def energy_for(turn, them):   # their energy so their first throw is on that turn
            return next(e for e in range(100) if (setattr(them, "energy", e) or first_throw(b, 1)) == turn)

        azu.energy = energy_for(ready, azu)
        self.assertTrue(b.wins_cmp(0))                     # Medicham has more Attack than Registeel
        self.assertEqual(holder.act(b.view(0)), FAST)      # the tie turn, and it wins CMP: hold
        # Swampert has more Attack than Medicham (Water Gun is a 1-turn move too).
        b.sides[1].mons[0] = them = mon("swampert", fast="WATER_GUN")
        them.hp = 1
        them.energy = energy_for(ready, them)
        self.assertFalse(b.wins_cmp(0))
        self.assertFalse(holder.holds(move))               # it loses CMP: throw now
        them.energy = energy_for(ready + 1, them)
        self.assertTrue(holder.holds(move))                # they're a turn short anyway: hold
        b.sides[1].mons[0] = azu                           # Registeel again
        azu.energy = energy_for(ready - 1, azu)
        self.assertFalse(holder.holds(move))               # they could throw first
        azu.energy = 0
        self.assertTrue(holder.holds(move))
        b.sides[1].switch_timer = 0
        self.assertTrue(holder.holds(move))                # they could switch it out, and nobody does
        self.assertFalse(_Holder(None, b, 0, careful=True).holds(move))
        b.sides[1].switch_timer = 90
        med.hp = 1
        self.assertFalse(holder.holds(move))               # their fast move would knock it out first
        med.hp = med.max_hp
        b.sides[1].shields = 1
        self.assertFalse(holder.holds(move))               # a shield: not a sure knockout
        b.sides[1].shields = 0
        b.sides[1].mons[1].hp = 0
        self.assertFalse(holder.holds(move))               # their last Pokémon: no farm to bank

    def test_a_hold_with_slack_survives_a_late_throw(self):
        # The phone (2026-12-11, 184251): Vigoroth held Rock Slide, a sure knockout, down to the last
        # Peck it could take, and fainted with it unthrown when the throw went a fast move late. With
        # slack, a hold must survive one more fast move of ours; a hold that does is kept.
        from mango_pomdp.planner import Planner, _Holder
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("registeel"), mon("swampert")]], seed=0, shields=0)
        med, reg = b.sides[0].mon, b.sides[1].mon
        med.energy, reg.hp, reg.energy = max(c.energy for c in med.charged), 1, 0
        b.sides[1].switch_timer = 90
        move = med.charged[0]
        med.hp = next(hp for hp in range(1, med.max_hp) if _Holder(None, b, 0).holds(move))   # the least that holds
        self.assertFalse(_Holder(None, b, 0, slack=1).holds(move))
        med.hp = med.max_hp
        self.assertTrue(_Holder(None, b, 0, slack=1).holds(move))
        self.assertEqual(Planner(gd, prior, rollouts=2, seed=1).hold_slack, 0)   # as before unless asked

    def test_a_hold_must_be_sure_at_every_timing_the_phone_gives(self):
        # The phone isn't always sure where their fast move is (2026-12-10, 151131: Ferrothorn's
        # timing 95/2/3): the hold must be sure at each timing it gives, not at the likeliest alone.
        from mango_pomdp.battle import View
        from mango_pomdp.planner import Planner

        class TimedView(View):   # as the phone bridge's ScreenView
            def __init__(self, state, side, phase_odds):
                super().__init__(state, side)
                self.busy, self.phase_odds = super().foe_timer[0], phase_odds

            @property
            def foe_timer(self):
                return self.busy, self.busy - 1

        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0, shields=0)
        bot = Planner(gd, prior, rollouts=2, seed=1)
        bot.start(0)
        bot.observe(b.log)
        med, azu = b.sides[0].mon, b.sides[1].mon
        med.energy, azu.hp = max(c.energy for c in med.charged), 1
        b.sides[1].switch_timer, bot.belief.counter.switch_ready = 90, 90
        phases = range(azu.fast.turns)

        def least(odds):   # the least HP of Medicham's that holds
            for hp in range(1, med.max_hp + 1):
                med.hp = hp
                if bot.holds(TimedView(b, 0, odds)):
                    return hp

        alone = [least([(p, 1.0)]) for p in phases]
        self.assertGreater(len(set(alone)), 1)   # the timing changes the hold here
        self.assertEqual(least([(p, 1 / len(phases)) for p in phases]), max(alone))
        view = TimedView(b, 0, [(p, 1.0) for p in phases])
        bot.holds(view)
        self.assertEqual(view.busy, super(TimedView, view).foe_timer[0])   # the view is left as it was

    def test_both_bots_hold_a_sure_knockout(self):
        from mango_pomdp.equilibrium import Equilibrium
        from mango_pomdp.planner import Planner
        for cls in (Planner, Equilibrium):
            b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0, shields=0)
            bot = cls(gd, prior, rollouts=2, seed=1)
            bot.start(0)
            bot.observe(b.log)
            med, azu = b.sides[0].mon, b.sides[1].mon
            med.energy, azu.hp = max(c.energy for c in med.charged), 1
            b.sides[1].switch_timer, bot.belief.counter.switch_ready = 90, 90
            self.assertEqual(bot.act(b.view(0)), FAST, cls.__name__)   # Azumarill is far from a charged move
            bot.belief.counter.energy[azu.species.id] = 100              # it could throw now: take the knockout
            self.assertFalse(bot.holds(b.view(0)))
            self.assertFalse(bot.holds(b.view(0), careful=False))

    def test_holding_a_knockout_says_nothing_about_their_moves(self):
        # Azumarill fast moves with 55 counted energy: enough for Ice Beam (55), not Play Rough or
        # Hydro Pump. Every style would throw a sure knockout, so before, holding read as "no Ice Beam".
        from mango_pomdp.planner import Planner
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0, shields=0)
        bot = Planner(gd, prior, rollouts=2, seed=1)
        bot.start(0)
        bot.observe(b.log)
        ice_beam = lambda: dict(bot.belief.moves_posterior("azumarill"))["ICE_BEAM"]   # noqa: E731

        def hold(turns):
            bot.belief.counter.energy["azumarill"] = 55
            for _ in range(turns):
                n = len(b.log)
                b.step([Scripted([WAIT] * 4), Scripted()])
                bot.observe(b.log[n:])

        before = ice_beam()
        b.sides[0].mon.hp = 30   # Ice Beam knocks Medicham out
        hold(4)
        self.assertTrue(any(e.kind == "fast" and e.side == 1 for e in b.log))
        # (Their fast move, now seen, re-draws the moves of the particles that had the other one.)
        self.assertAlmostEqual(ice_beam(), before, delta=0.02)
        b.sides[0].mon.hp = b.sides[0].mon.max_hp   # no knockout: holding with Ice Beam in hand is telling
        hold(4)
        self.assertLess(ice_beam(), before - 0.1)

    def test_a_noisy_mirror_isnt_sure_of_your_reply(self):
        from mango_pomdp.planner import Planner, _Noisy
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0)
        azu = b.sides[1].mon
        azu.energy = 100
        view = b.view(1)
        throws = [a for a in view.legal_actions() if a[0] in ("fast", "charged")]

        class Always:   # a base policy that always switches and always shields
            def act(self, view):
                return ("switch", 1)

            def shield(self, view, move):
                return True

            def replace(self, view):
                return 1

        never = _Noisy(Always(), 0.0, seed=1)
        self.assertEqual(never.act(view), ("switch", 1))
        self.assertTrue(never.shield(view, b.sides[0].mon.charged[0]))
        always = _Noisy(Always(), 1.0, seed=1)
        seen = {always.act(view) for _ in range(200)}
        self.assertEqual(seen, set(throws))                   # any fast or charged move, never the switch
        self.assertFalse(always.shield(view, b.sides[0].mon.charged[0]))
        p = Planner(gd, prior, rollouts=2, styles=("mirror",), seed=1, mirror_eps=0.2)
        p.start(0)
        self.assertIsInstance(p._their_policy(5, "mirror", b), _Noisy)
        from mango_pomdp.match import make_player
        twenty = make_player("planner-list-mirror-20", gd, prior, 1, rollouts=2, teams=[])
        self.assertEqual((twenty.mirror_eps, twenty.styles), (0.2, ("mirror",)))
        sure = Planner(gd, prior, rollouts=2, styles=("mirror",), seed=1)   # the default: no randomness
        sure.start(0)
        self.assertNotIsInstance(sure._their_policy(5, "mirror", b), _Noisy)

    def test_the_quantal_solver_runs_from_coin_flips_to_the_equilibrium(self):
        from mango_pomdp.equilibrium import solve_game, solve_logit
        rng = random.Random(1)
        for _ in range(40):
            n, m = rng.randint(1, 5), rng.randint(1, 5)
            M = [[rng.uniform(-1, 1) for _ in range(m)] for _ in range(n)]
            x, y, _ = solve_logit(M, 0.0, 0.0)
            for p in x + y:
                self.assertAlmostEqual(p, 1 / len(x) if p in x else 1 / len(y), places=6)
            self.assertEqual(solve_logit(M, 300.0, 300.0)[2], solve_game(M)[2])   # past SHARPEST: minimax
            for lr, lc in ((30.0, 10.0), (30.0, 30.0)):
                _, _, v = solve_logit(M, lr, lc)   # within the entropy terms of the minimax value
                self.assertLessEqual(abs(v - solve_game(M)[2]), math.log(n) / lr + math.log(m) / lc + 1e-6)
            x, y, _ = solve_logit(M, 10.0, 10.0)
            # A fixed point: each mix is the logit answer to the other's.
            ux = [sum(M[i][j] * y[j] for j in range(m)) for i in range(n)]
            uy = [-sum(M[i][j] * x[i] for i in range(n)) for j in range(m)]
            for j in range(m):
                want = math.exp(10 * uy[j]) / sum(math.exp(10 * u) for u in uy)
                self.assertAlmostEqual(y[j], want, delta=1e-4)
            for i in range(n):
                want = math.exp(10 * ux[i]) / sum(math.exp(10 * u) for u in ux)
                self.assertAlmostEqual(x[i], want, delta=1e-4)
        # Their sharpness shows in how they split close options: sloppier, closer to a coin flip.
        M = [[0.2, -0.1], [-0.3, 0.1]]
        sharp = solve_logit(M, 30, 30)[1]
        sloppy = solve_logit(M, 30, 2)[1]
        self.assertLess(abs(sloppy[0] - 0.5), abs(sharp[0] - 0.5))

    def test_the_quantal_player_guesses_no_type(self):
        from mango_pomdp.match import make_player
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0)
        bot = make_player("quantal", gd, prior, 1, rollouts=2)
        bot.start(0)
        bot.observe(b.log)
        self.assertEqual(set(bot.belief.style_posterior()), {"none"})
        self.assertIn(bot.act(b.view(0)), b.view(0).legal_actions())
        b.sides[1].mon.energy = 100
        bot.belief.counter.energy[b.sides[1].mon.species.id] = 100
        self.assertIn(bot.shield(b.view(0), b.sides[1].mon.charged[0]), (True, False))

    def test_the_equilibrium_bot_can_play_its_own_side_exactly_in_play_outs(self):
        from mango_pomdp.equilibrium import Equilibrium
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0)
        bot = Equilibrium(gd, prior, rollouts=2, seed=1, play_eps=0.2, play_eps_self=0.0)
        bot.start(0)
        mine, theirs = bot._controllers(b, 5)

        def eps(policy):   # down through the wrappers to the heuristic
            while not hasattr(policy, "eps"):
                policy = policy.base
            return policy.eps

        self.assertEqual((eps(mine), eps(theirs)), (0.0, 0.2))
        self.assertEqual(Equilibrium(gd, prior, play_eps=0.3).play_eps_self, 0.3)   # by default, the same

    def test_your_side_of_the_tree_picks_what_is_worst_for_the_bot(self):
        from mango_pomdp.pomcp import POMCPBoth, _ActionNode, _DecisionNode, _FoeTreeCtl, _TreeCtl
        bot = POMCPBoth(gd, prior, rollouts=2, styles=("mirror",), seed=1)
        b = Battle([[mon("medicham")], [mon("azumarill")]], seed=0)
        picks = {}
        for cls in (_TreeCtl, _FoeTreeCtl):
            root = _ActionNode()
            node = root.children["k"] = _DecisionNode()
            node.n = 20
            for a, q in (("good for the bot", 0.5), ("bad for the bot", -0.5)):
                an = node.actions[a] = _ActionNode()
                an.n, an.total = 10, 10 * q
            node.total = 0.0
            ctl = cls(bot, root, b, "baiter", None)
            picks[cls] = ctl._choose("k", ["good for the bot", "bad for the bot"], "good for the bot")
        self.assertEqual(picks[_TreeCtl], "good for the bot")
        self.assertEqual(picks[_FoeTreeCtl], "bad for the bot")

    def test_the_two_tree_bot_branches_on_your_throws_and_shields_blind(self):
        from mango_pomdp.match import make_player
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0)
        bot = make_player("pomcp-list-both", gd, prior, 1, rollouts=8, teams=[])
        bot.start(0)
        bot.observe(b.log)
        azu = b.sides[1].mon
        azu.energy = 100
        bot.belief.counter.energy[azu.species.id] = 100
        med = b.sides[0].mon
        med.energy = 100
        self.assertIn(bot.act(b.view(0)), b.view(0).legal_actions())
        self.assertTrue(any(k[0] == "foe-act" for k in bot._foe_root.children))   # your throws are in its tree
        decisions = []
        for move in azu.charged:   # whichever move is really coming, the same randomness gives the same call
            state = bot.rng.getstate()
            decisions.append(bot.shield(b.view(0), move))
            bot.rng.setstate(state)
        self.assertEqual(len(set(decisions)), 1)
        self.assertTrue(make_player("pomcp-list-both-all", gd, prior, 1, rollouts=2, teams=[]).all_decisions)

    def test_the_endgame_plays_the_exact_1v1_solution(self):
        from mango_pomdp.duel import DuelPlayer
        from mango_pomdp.planner import Planner
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("swampert")]], seed=0)
        p = Planner(gd, prior, rollouts=2, endgame=True, seed=1)
        p.start(0)
        p.observe(b.log)
        self.assertIsNone(p.endgame.player(b.view(0), p.belief))   # two left each: the planner plays
        for side in b.sides:   # down to one each
            side.mons[1].hp = 0
        dp = p.endgame.player(b.view(0), p.belief)
        self.assertIsInstance(dp, DuelPlayer)
        self.assertIn(p.act(b.view(0)), b.view(0).legal_actions())
        self.assertIs(p.endgame.player(b.view(0), p.belief), dp)   # one solve per pair of movesets

    def test_the_endgame_steps_aside_when_a_wait_puts_the_fast_moves_out_of_step(self):
        from mango_pomdp.planner import Planner
        b = Battle([[mon("medicham", fast="COUNTER")], [mon("swampert", fast="MUD_SHOT")]], seed=0)
        p = Planner(gd, prior, rollouts=2, endgame=True, seed=1)
        p.start(0)
        p.observe(b.log)
        dp = p.endgame.player(b.view(0), p.belief)
        self.assertEqual(dp.duel.n, (2, 2))
        self.assertEqual(dp.rhythm(b.view(0)), 0)          # both free: the start of the rhythm
        b.sides[1].busy_until, b.sides[1].fast_due = 1, 0   # their Mud Shot half done: Medicham waited a turn
        self.assertIsNone(dp.rhythm(b.view(0)))            # two-turn moves a turn apart fit no turn of the solution
        self.assertIn(p.act(b.view(0)), b.view(0).legal_actions())   # so the planner plays it instead

    def test_rollout_policy_catches_a_big_hit_on_a_resist(self):
        from mango_pomdp.planner import _Catcher
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill", charged=["ICE_BEAM", "HYDRO_PUMP"])]],
                   seed=0)
        b.sides[1].mon.energy = 75   # Hydro Pump's cost, so a baiter baits with Ice Beam now while we have shields
        catcher = _Catcher(Heuristic("baiter", eps=0), b, 0, "baiter")
        self.assertEqual(catcher.act(b.view(0)), SWITCH(1))
        b.sides[1].busy_until, b.sides[1].fast_due = 1, 0   # mid Bubble: throws next turn
        self.assertEqual(catcher.act(b.view(0)), WAIT)       # Psycho Cut would still be going then
        b.sides[1].mon.energy = 0
        b.turn = 10   # mid-matchup, where the baiter heuristic itself doesn't switch
        self.assertNotIn(catcher.act(b.view(0)), (WAIT, SWITCH(1)))   # nothing coming: plays on

    def test_planner_waits_to_catch(self):
        # Azumarill can throw next turn, when its Bubble ends. Medicham (Psycho Cut: 2 turns) can't
        # both fast move and be free then; Registeel on the bench resists Ice Beam. Waiting, then
        # switching on the throw turn, catches it.
        from mango_pomdp.planner import Planner
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill", charged=["ICE_BEAM", "HYDRO_PUMP"])]],
                   seed=0)
        b.sides[1].mon.energy = 55
        b.sides[1].busy_until, b.sides[1].fast_due = 1, 0
        p = Planner(gd, prior, rollouts=4, seed=1, styles=("baiter",))
        p.start(0)
        p.observe(b.log)
        p.belief.counter.energy["azumarill"] = 55
        cands = []
        p._best = lambda view, c, *a, **k: cands.extend(c) or c[0]
        p.act(b.view(0))
        self.assertIn(("catch", 1), cands)
        self.assertIn(SWITCH(1), cands)

    def test_farm_down_fast_moves_until_their_pokemon_goes_down(self):
        from mango_pomdp.planner import FARM, Planner, _Farm
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("registeel"), mon("skarmory")]], seed=0)
        b.sides[0].mon.energy = 100
        farm = _Farm(Scripted([CHARGED(0)]), b, 0)
        self.assertEqual(farm.act(b.view(0)), FAST)        # energy for a charged move, but farming
        b.sides[1].mon.hp = 0
        self.assertEqual(farm.act(b.view(0)), CHARGED(0))  # their Pokémon is down: back to the plan
        p = Planner(gd, prior, rollouts=4, seed=0)
        p.start(0)
        b = Battle([[mon("medicham"), mon("azumarill")], [mon("registeel"), mon("skarmory")]], seed=0)
        p.observe(b.log)
        b.sides[0].mon.energy = 100
        self.assertIn(p.act(b.view(0)), b.view(0).legal_actions())
        self.assertEqual(FARM, ("farm", 0))

    def test_planner_beats_random(self):
        rng = random.Random(7)
        score = 0.0
        for g in range(6):
            teams = [prior.sample_team(rng), prior.sample_team(rng)]
            for mine, theirs in ((teams[0], teams[1]), (teams[1], teams[0])):
                b = play(gd, [mine, theirs], [make_player("planner", gd, prior, g, rollouts=6),
                                              make_player("random", gd, prior, g)], seed=g)
                score += {0: 1, -1: 0.5, 1: 0}[b.winner]
        self.assertGreaterEqual(score / 12, 0.7)

    def test_pomcp_without_a_tree_is_the_rollout_planner(self):
        from mango_pomdp.planner import Planner
        from mango_pomdp.pomcp import POMCP
        rng = random.Random(3)
        teams = [prior.sample_team(rng), prior.sample_team(rng)]
        logs = []
        for p in (Planner(gd, prior, rollouts=4, seed=5), POMCP(gd, prior, rollouts=4, seed=5, depth=0)):
            b = play(gd, teams, [p, Heuristic("baiter", seed=2)], seed=9)
            logs.append([(e.turn, e.kind, e.side, getattr(e, "move", None)) for e in b.log])
        self.assertEqual(logs[0], logs[1])

    def test_pomcp_settings_from_the_player_name(self):
        from mango_pomdp.match import valid_player
        p = make_player("pomcp:depth=4,lean=0.75,c=2,fpu=0", gd, prior, seed=1)
        self.assertEqual((p.max_depth, p.lean, p.c, p.fpu), (4, 0.75, 2.0, 0.0))
        self.assertEqual(p.name, "pomcp:depth=4,lean=0.75,c=2,fpu=0")
        self.assertEqual(make_player("pomcp@catch:depth=2", gd, prior, seed=1).max_depth, 2)
        self.assertTrue(valid_player("pomcp-list-mixed:depth=16"))
        self.assertFalse(valid_player("pomcp:depht=4"))
        self.assertFalse(valid_player("planner:depth=4"))   # settings are only for POMCP
        with self.assertRaises(ValueError):
            make_player("planner:depth=4", gd, prior, seed=1)

    def test_ranking_against_real_results(self):
        from experiments.top_players import auc, brier
        self.assertEqual(auc([(0.9, True), (0.8, True), (0.2, False)]), 1.0)
        self.assertEqual(auc([(0.1, True), (0.9, False)]), 0.0)
        self.assertEqual(auc([(0.5, True), (0.5, False)]), 0.5)          # ties count half
        self.assertEqual(auc([(0.6, True), (0.4, True), (0.5, False)]), 0.5)
        self.assertNotEqual(auc([(0.5, True)]), auc([(0.5, True)]))      # nan without a lost battle
        self.assertAlmostEqual(brier([(0.8, True), (0.3, False)]), (0.04 + 0.09) / 2)

    def test_pomcp_grows_a_tree_below_each_option(self):
        from mango_pomdp.pomcp import POMCP
        b = Battle([[mon("medicham"), mon("azumarill"), mon("registeel")],
                    [mon("swampert"), mon("skarmory"), mon("altaria")]], seed=0)
        p = POMCP(gd, prior, rollouts=12, seed=1, depth=4)
        p.start(0)
        p.observe(b.log)
        keep = {}
        cands = [FAST, SWITCH(1)]
        out = p.outcomes(b.view(0), cands, first=True, rollouts=12, keep=keep)
        self.assertEqual([len(o) for o in out], [12, 12])
        roots = keep["roots"]
        self.assertEqual([r.n for r in roots], [12, 12])
        self.assertTrue(all(r.children for r in roots))   # later decisions got their own nodes
        p.outcomes(b.view(0), cands, first=True, rollouts=6, keep=keep)
        self.assertEqual([r.n for r in roots], [18, 18])   # a second call carries on the same trees

    def test_adaptive_rollouts_stop_when_the_comparison_is_clear(self):
        from experiments.regret import settled
        self.assertTrue(settled([[1, 1, 1, 1], [0, 0, 0, 0]], 1)[0])         # clearly worse
        self.assertTrue(settled([[1, 0, 1, 0], [1, 0, 1, 0]], 1)[0])         # the same every time: a tie
        done, gap, se = settled([[1, 0, 1, 0, 1, 1], [0, 1, 1, 0, 1, 0]], 1)
        self.assertFalse(done)                                               # too close to call yet
        self.assertAlmostEqual(gap, 1 / 6)

    def test_pomcp_beats_random(self):
        rng = random.Random(7)
        score = 0.0
        for g in range(10):   # 20 games: in 12, one game turning on a CMP tie moves it by 0.08
            teams = [prior.sample_team(rng), prior.sample_team(rng)]
            for mine, theirs in ((teams[0], teams[1]), (teams[1], teams[0])):
                b = play(gd, [mine, theirs], [make_player("pomcp", gd, prior, g, rollouts=6),
                                              make_player("random", gd, prior, g)], seed=g)
                score += {0: 1, -1: 0.5, 1: 0}[b.winner]
        self.assertGreaterEqual(score / 20, 0.7)


mega = load("mega_great_league")


def mega_mon(sid, fast, *charged):
    return Mon.build(mega, sid, fast, charged)


holiday = load("holiday_cup")


def holiday_mon(sid, fast, *charged):
    return Mon.build(holiday, sid, fast, charged)


class FormTests(unittest.TestCase):
    """Form changes, checked against PvPoke's Battle.js."""

    def test_aegislash_turns_to_blade_to_throw_and_back_to_shield_to_shield(self):
        # Shield form's fast moves deal 1 damage and give 6 energy. Any charged move turns it to Blade
        # form first, so the move hits with Blade's Attack, and its fast move is the real Psycho Cut.
        # Shielding in Blade form turns it back to Shield form, and so does a switch.
        aeg = holiday_mon("aegislash_shield", "AEGISLASH_CHARGE_PSYCHO_CUT", "SHADOW_BALL", "GYRO_BALL")
        lax = holiday_mon("snorlax", "LICK", "BODY_SLAM", "SUPER_POWER")
        lax.hp = 10_000
        shield_stats = (aeg.species.atk, aeg.species.def_)
        b = Battle([[aeg, holiday_mon("lopunny", "LOW_KICK", "TRIPLE_AXEL", "THUNDER_PUNCH")], [lax]], seed=0)
        b.step([Scripted(), Scripted()])
        b.step([Scripted(), Scripted()])
        fast = next(e for e in b.log if e.kind == "fast" and e.side == 0)
        self.assertEqual((fast.info["damage"], aeg.energy), (1, 6))
        aeg.energy = 100
        b.step([Scripted([CHARGED(0)]), Scripted()])
        hit = next(e for e in reversed(b.log) if e.kind == "charged")
        self.assertEqual(aeg.form, "blade")
        self.assertAlmostEqual(aeg.species.atk, 172.933, places=2)   # PvPoke's Blade form at level 24
        self.assertAlmostEqual(aeg.species.def_, 69.549, places=2)
        self.assertEqual(hit.info["damage"], damage(holiday.moves["SHADOW_BALL"], aeg.species, lax.species))
        self.assertEqual(aeg.fast.id, "PSYCHO_CUT")
        b.step([Scripted([WAIT]), Scripted()])   # the pause after it: stays in
        energy = aeg.energy
        b.step([Scripted(), Scripted()])
        b.step([Scripted(), Scripted()])
        self.assertEqual(aeg.energy - energy, 9)
        # What was seen is the move Shield form lists, and the other side sees the real one now.
        self.assertEqual(b.seen[0]["aegislash_shield"]["fast"].id, "AEGISLASH_CHARGE_PSYCHO_CUT")
        self.assertEqual(b.view(1).foe_in_form(holiday.moves["AEGISLASH_CHARGE_PSYCHO_CUT"]).id, "PSYCHO_CUT")
        self.assertEqual(holiday.species["aegislash_shield"].base_id("PSYCHO_CUT"), "AEGISLASH_CHARGE_PSYCHO_CUT")
        lax.energy = 100
        b.step([Scripted(shields=True), Scripted([CHARGED(0)])])
        self.assertEqual((aeg.form, aeg.fast.id), ("", "AEGISLASH_CHARGE_PSYCHO_CUT"))
        self.assertEqual((aeg.species.atk, aeg.species.def_), shield_stats)
        b.step([Scripted([WAIT]), Scripted()])
        aeg.energy = 100
        b.step([Scripted([CHARGED(1)]), Scripted()])
        self.assertEqual(aeg.form, "blade")
        b.step([Scripted([SWITCH(1)]), Scripted()])   # a free switch, in the pause
        self.assertEqual((aeg.form, aeg.fast.id), ("", "AEGISLASH_CHARGE_PSYCHO_CUT"))
        self.assertEqual((aeg.species.atk, aeg.species.def_), shield_stats)

    def test_minior_drops_its_shell_under_half_hp_for_good(self):
        # Meteor form (PvPoke: the same IVs at level 44 under the CP cap) until a hit leaves it under
        # half HP, then Core form, through switches too. The hit that breaks the shell lands on Meteor.
        core = holiday.species["minior_core"]
        minior = holiday_mon("minior_core", "ROLLOUT", "ACROBATICS", "POWER_GEM")
        self.assertEqual(minior.form, "meteor")
        self.assertAlmostEqual(minior.species.atk, 98.046, places=2)
        self.assertAlmostEqual(minior.species.def_, 168.542, places=2)
        meteor = minior.species
        lop = holiday_mon("lopunny", "LOW_KICK", "TRIPLE_AXEL", "THUNDER_PUNCH")
        minior.hp = int(minior.max_hp * 0.55)
        lop.energy = 100
        b = Battle([[lop], [minior, holiday_mon("snorlax", "LICK", "BODY_SLAM", "SUPER_POWER")]], seed=0)
        b.step([Scripted([CHARGED(1)]), Scripted()])
        hit = next(e for e in reversed(b.log) if e.kind == "charged")
        self.assertEqual(hit.info["damage"], damage(holiday.moves["THUNDER_PUNCH"], lop.species, meteor))
        self.assertLess(minior.hp * 2, minior.max_hp)
        self.assertEqual((minior.form, minior.species.atk, minior.species.def_), ("core", core.atk, core.def_))
        b.step([Scripted(), Scripted([SWITCH(1)])])
        self.assertEqual(minior.form, "core")   # no going back
        # Built at under half HP, or given it before a battle is made from it: Core.
        self.assertEqual(Mon(core, minior.fast, minior.charged, hp=40).form, "core")
        m = holiday_mon("minior_core", "ROLLOUT", "ACROBATICS", "POWER_GEM")
        m.hp = 40
        Battle.from_sides([b.sides[0].clone(), type(b.sides[1])([m], 2)], 0, 0, [{}, {}])
        self.assertEqual(m.form, "core")

    def test_disguise_blocks_the_first_charged_move_and_stays_busted(self):
        mimikyu = mega_mon("mimikyu", "SHADOW_CLAW", "SHADOW_SNEAK", "PLAY_ROUGH")
        melmetal = mega_mon("melmetal", "THUNDER_SHOCK", "DOUBLE_IRON_BASH", "DYNAMIC_PUNCH")
        melmetal.energy = 100
        b = Battle([[melmetal], [mimikyu, mega_mon("altaria", "DRAGON_BREATH", "FLAMETHROWER", "MOONBLAST")]], seed=0)
        hp = mimikyu.hp
        self.assertFalse(Heuristic("shielder", eps=0).shield(b.view(1), melmetal.charged[0]))
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertEqual(hp - mimikyu.hp, 1)       # Melmetal threw instead of fast moving: just the block
        self.assertEqual((mimikyu.form, mimikyu.def_stage), ("busted", -1))
        self.assertEqual(b.sides[1].shields, 2)    # Disguise isn't a shield
        b.step([Scripted(), Scripted()])           # the pause after it: Mimikyu stays in
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertGreater(hp - 1 - mimikyu.hp, 1)
        b.step([Scripted(), Scripted([SWITCH(1)])])
        self.assertEqual(mimikyu.def_stage, -1)    # a switch doesn't clear Busted's −1 defense

    def test_cramorant_spits_its_catch_at_whoever_hits_it(self):
        for hp_share, catch, stages in ((1.0, "gulping", (0, -1)), (0.4, "gorging", (-2, 0))):
            cramorant = mega_mon("cramorant", "PECK", "DIVE", "FLY")
            melmetal = mega_mon("melmetal", "THUNDER_SHOCK", "DOUBLE_IRON_BASH", "DYNAMIC_PUNCH")
            cramorant.hp = int(cramorant.max_hp * hp_share)
            cramorant.energy = melmetal.energy = 100
            b = Battle([[cramorant], [melmetal]], seed=0)
            b.step([Scripted([CHARGED(0)]), Scripted()])
            self.assertEqual(cramorant.form, catch)
            b.step([Scripted(), Scripted([CHARGED(0)])])
            gulp = [e for e in b.log if e.kind == "gulp"]
            self.assertEqual(len(gulp), 1)
            self.assertEqual(gulp[0].info["damage"], int(0.15 * melmetal.max_hp) + 1)
            # Cramorant's Peck, started the turn Melmetal threw, lands right after the throw and the spit.
            after = b.log[b.log.index(gulp[0]) + 1:]
            peck = [e for e in after if e.kind == "fast" and e.side == 0]
            self.assertEqual(len(peck), 1)
            self.assertEqual(gulp[0].info["target_hp"] - melmetal.hp, gulp[0].info["damage"] + peck[0].info["damage"])
            self.assertEqual((melmetal.atk_stage, melmetal.def_stage), stages)
            self.assertEqual(cramorant.form, "")

    def test_a_charged_move_goes_before_the_fast_move_that_would_knock_its_user_out(self):
        # Low on HP with energy for a throw, against a fast move that would finish it: the throw
        # goes first, then the fast move lands right after it, unless the throw knocked its user out.
        for their_hp, survives in ((200, True), (1, False)):
            me = mega_mon("mimikyu", "SHADOW_CLAW", "SHADOW_SNEAK", "PLAY_ROUGH")
            foe = mega_mon("blaziken", "EMBER", "AURA_SPHERE", "BLAST_BURN")
            me.hp, me.energy, foe.hp = 2, 100, their_hp
            b = Battle([[me], [foe]], seed=0, shields=0)
            b.step([Scripted([CHARGED(0)]), Scripted()])   # they start Ember the turn I throw
            kinds = [(e.side, e.kind) for e in b.log if e.turn == 0 and e.kind != "enter"]
            if survives:   # Shadow Sneak lands, then their Ember: it still knocks me out
                self.assertEqual(kinds[:2], [(0, "charged"), (1, "fast")])
                self.assertEqual(me.hp, 0)
                self.assertLess(foe.hp, 200)
            else:          # Shadow Sneak knocks them out, which cancels their Ember
                self.assertEqual(kinds[0], (0, "charged"))
                self.assertNotIn((1, "fast"), kinds)
                self.assertEqual((me.hp, foe.hp), (2, 0))

    def test_every_charged_move_takes_10_seconds_off_both_switch_timers(self):
        from mango_pomdp.battle import CHARGED_SWITCH_TURNS
        from mango_pomdp.belief import EnergyCounter
        for shield in (False, True):
            team = lambda: [mega_mon("medicham", "COUNTER", "ICE_PUNCH", "PSYCHIC"),   # noqa: E731
                            mega_mon("azumarill", "BUBBLE", "ICE_BEAM", "PLAY_ROUGH")]
            b = Battle([team(), team()], seed=0)
            b.sides[0].mon.energy = 100
            mine, theirs = EnergyCounter(), EnergyCounter()   # side 0's count of side 1, and side 1's of side 0
            b.step([Scripted([SWITCH(1)]), Scripted([SWITCH(1)])])   # both switch: 45 s timers
            self.assertEqual([x.switch_timer for x in b.sides], [SWITCH_TURNS - 1] * 2)
            b.sides[0].mon.energy = 100
            b.step([Scripted([CHARGED(0)]), Scripted(shields=shield)])
            self.assertEqual([x.switch_timer for x in b.sides], [SWITCH_TURNS - 2 - CHARGED_SWITCH_TURNS] * 2)
            for e in b.log:   # what each side counts of the other's timer agrees
                (mine.observe if e.side == 1 else mine.own)(e)
                (theirs.observe if e.side == 0 else theirs.own)(e)
            self.assertEqual(max(0, mine.switch_ready - b.turn), b.sides[1].switch_timer)
            self.assertEqual(max(0, theirs.switch_ready - b.turn), b.sides[0].switch_timer)

    def test_the_baiter_baits_only_when_the_bait_is_credible(self):
        from mango_pomdp.policies import ThrowContext, preferred_throw
        marowak = mega_mon("marowak", "MUD_SLAP", "BONE_CLUB", "ROCK_SLIDE")
        jumpluff, melmetal = mega.species["jumpluff"], mega.species["melmetal"]

        def throw(energy, target, shields=1, hp=None):
            ctx = ThrowContext(marowak.species, marowak.charged, energy, 0, target,
                               target.hp if hp is None else hp, 0, shields)
            i = preferred_throw("baiter", ctx)
            return None if i is None else marowak.charged[i].name

        self.assertIsNone(throw(35, jumpluff))   # Bone Club does 8: no bait while Rock Slide (40) is out of reach
        # Rock Slide is in reach, but at 51 of a full Jumpluff's 153 HP it isn't worth a shield: there's
        # nothing to bait toward, so throw it. Once it would knock Jumpluff out, the bait is on.
        self.assertEqual(throw(50, jumpluff), "Rock Slide")
        self.assertEqual(throw(50, jumpluff, hp=50), "Bone Club")
        self.assertEqual(throw(40, jumpluff, hp=5), "Bone Club")   # it would knock them out
        self.assertEqual(throw(40, melmetal), "Bone Club")   # super effective: the best move anyway
        self.assertEqual(throw(50, jumpluff, shields=0), "Rock Slide")   # no shields: the bigger hit

    def test_a_cmp_tie_says_who_went_first(self):
        # Swampert (more attack) and Medicham both throw on the same turn: Swampert goes first.
        def tie(medicham_hp=None):
            b = Battle([[mon("swampert")], [mon("medicham")]], seed=0, shields=0)
            for side in b.sides:
                side.mon.energy = 100
            if medicham_hp:
                b.sides[1].mon.hp = medicham_hp
            self.assertTrue(b.wins_cmp(0))
            b.step([Scripted([CHARGED(0)]), Scripted([CHARGED(0)])])
            return [e for e in b.log if e.kind == "charged"]

        first, second = tie()
        self.assertEqual((first.side, first.info["cmp"], first.info["cmp_by"]), (0, "first", "attack"))
        self.assertEqual((second.side, second.info["cmp"]), (1, "second"))
        (only,) = tie(medicham_hp=1)   # Swampert's move knocks Medicham out: its own never goes off
        self.assertEqual(only.info["cmp_canceled"], mon("medicham").charged[0].id)
        b = Battle([[mon("swampert")], [mon("medicham")]], seed=0)
        b.sides[0].mon.energy = 100
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertNotIn("cmp", next(e for e in b.log if e.kind == "charged").info)   # no tie, nothing to say

    def test_a_shield_decision_in_a_cmp_tie_knows_who_went_first(self):
        class Asks(Scripted):   # throws, and notes the battle's tie when asked to shield
            def __init__(self, actions):
                super().__init__(actions)
                self.ties = []

            def shield(self, view, move):
                self.ties.append(view._b.tie)
                self.queued = view.queued_after
                return False

        b = Battle([[mon("medicham")], [mon("swampert")]], seed=0)
        for side in b.sides:
            side.mon.energy = 100
        medicham = Asks([CHARGED(0)])
        b.step([medicham, Scripted([CHARGED(0)])])   # Swampert has more attack: it goes first
        ((first, _), (second, move)) = medicham.ties[0]["order"]
        self.assertEqual((first, second, medicham.ties[0]["by"]), (1, 0, "attack"))
        self.assertEqual(move, b.sides[0].mon.charged[0].id)
        self.assertEqual(medicham.queued, 0)   # its own move, coming right after
        self.assertIsNone(b.tie)   # only while the turn's charged moves land

    def test_shielding_in_a_cmp_tie_you_lost_saves_your_knockout(self):
        # Their Swampert won CMP; its move would knock your Medicham out, and your Medicham's queued
        # move knocks Swampert out. The bots weigh a shield by playing the turn out: with it, your move
        # lands right after theirs, as in the engine.
        from mango_pomdp.planner import take_throw
        for shield in (False, True):
            b = Battle([[mon("medicham")], [mon("swampert")]], seed=0)
            med, swa = b.sides[0].mon, b.sides[1].mon
            med.energy, swa.energy, swa.hp = 100, 100, 5
            med.hp = damage(swa.charged[0], swa.species, med.species)   # theirs would knock you out
            take_throw(b, 0, swa.charged[0], shield, [Scripted(), Scripted()], mine=0)
            self.assertEqual(b.winner, 0 if shield else 1)

    def test_the_baiter_baits_only_toward_a_move_worth_shielding(self):
        # Your last game: Stunfisk's Discharge does 15 to your Hippowdon, Mud Bomb 45 of its 142 HP.
        # Mud Bomb isn't worth a shield, so there's nothing to bait toward: throw Mud Bomb.
        from mango_pomdp.policies import ThrowContext, preferred_throw
        stunfisk = mega_mon("stunfisk", "THUNDER_SHOCK", "DISCHARGE", "MUD_BOMB")
        hippowdon = mega.species["hippowdon"]

        def throw(hp=134, me=148, incoming=None, shields=2):
            ctx = ThrowContext(stunfisk.species, stunfisk.charged, 50, 0, hippowdon, hp, 0, shields, me, incoming)
            return stunfisk.charged[preferred_throw("baiter", ctx)].name

        self.assertEqual(throw(), "Mud Bomb")
        self.assertEqual(throw(hp=40), "Discharge")             # now Mud Bomb knocks it out: bait
        self.assertEqual(throw(hp=40, me=5, incoming=6), "Mud Bomb")   # about to faint: no later throw

    def test_shielding_keeps_cramorants_catch(self):
        cramorant = mega_mon("cramorant", "PECK", "DIVE", "FLY")
        melmetal = mega_mon("melmetal", "THUNDER_SHOCK", "DOUBLE_IRON_BASH", "DYNAMIC_PUNCH")
        cramorant.energy = melmetal.energy = 100
        b = Battle([[cramorant], [melmetal]], seed=0)
        b.step([Scripted([CHARGED(0)]), Scripted()])
        b.step([Scripted(shields=True), Scripted([CHARGED(0)])])
        self.assertEqual(cramorant.form, "gulping")
        self.assertFalse(any(e.kind == "gulp" for e in b.log))

    def test_morpeko_alternates_aura_wheel_types(self):
        morpeko = mega_mon("morpeko_full_belly", "THUNDER_SHOCK", "AURA_WHEEL_ELECTRIC", "PSYCHIC_FANGS")
        quagsire = mega_mon("quagsire", "MUD_SHOT", "AQUA_TAIL", "STONE_EDGE")
        quagsire.hp = 10_000
        morpeko.energy = 100
        b = Battle([[morpeko, mega_mon("altaria", "DRAGON_BREATH", "FLAMETHROWER", "MOONBLAST")], [quagsire]], seed=0)
        types = []
        for _ in range(2):
            b.step([Scripted([CHARGED(0)]), Scripted()])
            b.step([Scripted([WAIT]), Scripted()])   # the pause after it: stays in
            types.append(next(e for e in reversed(b.log) if e.kind == "charged").info["type"])
        self.assertEqual(types, ["electric", "dark"])
        self.assertEqual(morpeko.form, "")
        morpeko.energy = 100
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertEqual(morpeko.form, "hangry")
        # The other side sees the form, so it knows the Aura Wheel it saw is Dark now.
        self.assertEqual(b.view(1).foe_in_form(mega.moves["AURA_WHEEL_ELECTRIC"]).type, "dark")
        b.step([Scripted([SWITCH(1)]), Scripted()])   # a free switch, in the pause
        self.assertEqual((morpeko.form, morpeko.charged[0].id), ("", "AURA_WHEEL_ELECTRIC"))
        self.assertEqual({e.move.id for e in b.log if e.kind == "charged"}, {"AURA_WHEEL_ELECTRIC"})
        self.assertEqual(b.view(1).foe_in_form(mega.moves["AURA_WHEEL_ELECTRIC"]).type, "electric")
        # Any charged move flips the form, not just Aura Wheel: Psychic Fangs, then a Dark Aura Wheel.
        morpeko = mega_mon("morpeko_full_belly", "THUNDER_SHOCK", "AURA_WHEEL_ELECTRIC", "PSYCHIC_FANGS")
        morpeko.energy = 100
        b = Battle([[morpeko], [mega_mon("quagsire", "MUD_SHOT", "AQUA_TAIL", "STONE_EDGE")]], seed=0)
        b.sides[1].mon.hp = 10_000
        b.step([Scripted([CHARGED(1)]), Scripted()])
        self.assertEqual(morpeko.form, "hangry")
        b.step([Scripted([CHARGED(0)]), Scripted()])
        self.assertEqual(next(e for e in reversed(b.log) if e.kind == "charged").info["type"], "dark")


class TopTeamTests(unittest.TestCase):
    def test_every_team_decodes_to_legal_moves(self):
        self.assertEqual([len(mega.team_pool(s)) for s in ("pvpoke", "mine", "faced")], [48, 4, 63])
        self.assertEqual(mega.team_pool("pvpoke"), list(range(48)))   # PvPoke's rows keep their numbers
        for t in mega.teams:
            self.assertEqual(len(t.spec), 3)
            for sid, f, cs in t.spec:
                self.assertTrue(mega.moves[f].is_fast)
                self.assertEqual(len(cs), 2)
                self.assertTrue(all(not mega.moves[c].is_fast for c in cs))

    def test_your_battles_decode_to_the_right_forms(self):
        mine = [mega.teams[k].species for k in mega.team_pool("mine")]
        self.assertEqual(mine[0], ("thievul", "blaziken", "jumpluff"))   # the team you used most, lead first
        faced = {s for k in mega.team_pool("faced") for s in mega.teams[k].species}
        self.assertTrue({"stunfisk_galarian", "stunfisk", "forretress_shadow", "ninetales_alolan",
                         "morpeko_full_belly"} <= faced)

    def test_list_prior_narrows_to_teams_with_that_lead(self):
        from mango_pomdp.team_prior import TeamListPrior
        pvpoke = [mega.teams[k] for k in mega.team_pool("pvpoke")]
        listed = TeamListPrior(mega, pvpoke, fallback=TeamPrior(mega))
        rng = random.Random(0)
        leads = [listed.complete_team(rng, ["cramorant"]) for _ in range(300)]
        fits = {tuple(t.species) for t in pvpoke if "cramorant" in t.species}
        self.assertTrue(all(any(set(team) == set(f) for f in fits) for team in leads))
        led = sum(any(team == list(f) for f in fits if f[0] == "cramorant") for team in leads)
        self.assertGreater(led / len(leads), 0.7)
        # Nothing listed fits: the structured prior fills it in instead.
        self.assertEqual(len(listed.complete_team(rng, ["carbink"])), 3)

    def test_planner_with_the_list_plays_either_side(self):
        gamedata.use("mega_great_league")
        try:
            for g in range(2):
                mine, theirs = list(mega.teams[24].spec), list(mega.teams[g].spec)
                me = make_player("planner-list", mega, TeamPrior(mega), g, rollouts=4, teams=mega.teams[:24])
                teams, players = ([mine, theirs], [me, Heuristic("baiter", seed=g)]) if g == 0 else \
                    ([theirs, mine], [Heuristic("baiter", seed=g), me])
                b = play(mega, teams, players, seed=g)
                self.assertTrue(b.done)
        finally:
            gamedata.use("great_league")


class PlayTests(unittest.TestCase):
    def test_a_human_can_play_a_whole_battle(self):
        from experiments.play import Human
        said, asked = [], []

        def ask(prompt):
            asked.append(prompt)
            if "Shield" in prompt:
                return "y"
            if "Bring in" in prompt:
                return "1"
            return ["", "a", "1", "2", "s1", "w", "x"][len(asked) % 7]   # "x" is not a command: asked again

        gamedata.use("mega_great_league")
        try:
            you = Human(mega, ask=ask, say=said.append)
            b = play(mega, [list(mega.teams[24].spec), list(mega.teams[2].spec)], [you, Heuristic("baiter", seed=1)], seed=2)
        finally:
            gamedata.use("great_league")
        self.assertTrue(b.done)
        self.assertTrue(any("YOU" in s and "THEM" in s for s in said))
        self.assertTrue(any("Shield" in a for a in asked))

    def test_your_own_bot_from_a_file(self):
        # example_bot.py, and a bot that records what it's handed: a shield call never learns the move.
        import os
        import tempfile
        from mango_pomdp.match import OutsideBot, valid_player
        self.assertTrue(valid_player("example_bot.py"))
        self.assertFalse(valid_player("no_such_bot.py"))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "recorder.py")
            with open(path, "w") as f:
                f.write("from mango_pomdp.battle import FAST\n"
                        "class Bot:\n"
                        "    def __init__(self, seed): self.shields, self.events, self.side = [], 0, None\n"
                        "    def start(self, side): self.side = side\n"
                        "    def observe(self, events): self.events += len(events)\n"
                        "    def act(self, view): return FAST\n"
                        "    def shield(self, *args): self.shields.append(len(args)); return True\n"
                        "    def replace(self, view): return view.me.bench()[0]\n")
            gamedata.use("mega_great_league")
            try:
                for name in ("example_bot.py", path):
                    bot = make_player(name, mega, prior, 1)
                    self.assertIsInstance(bot, OutsideBot)
                    b = play(mega, [list(mega.teams[24].spec), list(mega.teams[2].spec)],
                             [Heuristic("nuker", seed=1), bot], seed=2)
                    self.assertTrue(b.done, name)
                rec = bot.bot
            finally:
                gamedata.use("great_league")
        self.assertEqual(rec.side, 1)
        self.assertGreater(rec.events, 0)
        self.assertTrue(rec.shields)
        self.assertEqual(set(rec.shields), {1})   # shield(view): no move

    def test_a_time_limit_caps_every_decision(self):
        # 10,000 rollouts would take tens of seconds a decision; with ms=50 they stop near 50 ms.
        import time
        from mango_pomdp.match import valid_player
        name = "pomcp-list-both-all:z_switch=2,ms=50"
        self.assertTrue(valid_player(name))
        gamedata.use("mega_great_league")
        try:
            pool = mega.team_pool("pvpoke")
            bot = make_player(name, mega, TeamPrior(mega), 1, rollouts=10_000, teams=[mega.teams[k] for k in pool[1:]])
            self.assertEqual(bot.time_limit, 0.05)
            self.assertEqual(make_player(name + ",rollouts=7", mega, prior, 1, rollouts=10_000, teams=[]).rollouts, 7)
            took = []
            for meth in ("act", "shield", "replace"):
                def timed(*args, f=getattr(bot, meth)):
                    t = time.perf_counter()
                    out = f(*args)
                    took.append(time.perf_counter() - t)
                    return out
                setattr(bot, meth, timed)
            b = play(mega, [list(mega.teams[pool[0]].spec), list(mega.teams[pool[1]].spec)],
                     [bot, Heuristic("baiter", seed=2)], seed=3)
        finally:
            gamedata.use("great_league")
        self.assertTrue(b.done)
        self.assertGreater(bot.decisions, 0)
        self.assertLess(max(took), 1.0)   # uncapped, tens of seconds; the room is for a busy computer

    def test_out_of_time_before_two_rounds_it_keeps_the_default(self):
        import time
        b = Battle([[mon("medicham"), mon("registeel")], [mon("swampert"), mon("azumarill")]], seed=0)
        bot = make_player("pomcp-list-both-all:ms=500", gd, prior, 1, rollouts=50, teams=[])
        bot.start(0)
        bot.observe(b.log)
        cands = [FAST, SWITCH(1)]
        for default in (0, 1):
            bot._deadline = time.perf_counter() - 1   # already past: no round fits
            self.assertEqual(bot._best(b.view(0), cands, lambda b, a, ctrls: None, default, first=True), cands[default])


class ArenaTests(unittest.TestCase):
    """The browser simulator (experiments.arena), run without its pacing or its web server."""

    def setUp(self):
        gamedata.use("mega_great_league")

    def tearDown(self):
        gamedata.use("great_league")

    def game(self, **kw):
        from experiments.arena import Game
        pool = mega.team_pool("pvpoke")
        mine = pool[24]
        ours = set(mega.teams[mine].species)
        theirs = next(k for k in pool if k != mine and not ours & set(mega.teams[k].species))
        opts = dict(opponent="baiter", mode="realtime", shield_secs=0, replace_secs=0, seed=3, log=None, battles=None,
                    pace=False)
        opts.update(kw)
        return Game(mega, TeamPrior(mega), mine, theirs, **opts)

    def test_real_time_caps_the_bot_at_a_turn(self):
        from experiments.arena import TURN_SECONDS
        bot = "pomcp-list-both-all:z_switch=2"
        self.assertEqual(self.game(opponent=bot, rollouts=4).foe.time_limit, TURN_SECONDS)
        self.assertIsNone(self.game(opponent=bot, rollouts=4, mode="turns").foe.time_limit)

    def test_a_game_plays_through_and_is_logged(self):
        import json
        import tempfile
        from pathlib import Path
        from experiments.arena import record
        log = Path(tempfile.mkdtemp()) / "games.jsonl"
        for seed in (3, 4):
            g = self.game(opponent="planner-list", rollouts=4, coach=True, seed=seed, log=log)
            g.run()
            s = g.state()
            self.assertEqual(s["phase"], "over", s["error"])
            self.assertIn(s["result"]["winner"], ("you", "them", "tie"))
            self.assertTrue(s["result"]["timeline"])
            json.dumps(s)   # what the page gets is plain JSON
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        (r,) = record(log)
        self.assertEqual((r["opponent"], r["games"]), ("planner-list", 2))

    def test_the_page_sees_only_what_your_screen_shows(self):
        import json
        g = self.game(info=False)
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, list(mega.teams[g.theirs].spec))], seed=1)
        g._publish()
        shown = json.dumps(g.state())
        lead, *bench = (mega.species[s].name for s in mega.teams[g.theirs].species)
        self.assertIn(lead, shown)
        for name in bench:
            self.assertNotIn(name, shown)
        self.assertIsNone(g.state()["foe"]["energy"])
        blind = self.game(opponent="blind")
        self.assertIn(blind.opponent, ("planner-list-mixed", "pomcp-list-mixed"))
        self.assertEqual(blind.state()["opponent"], "hidden")

    def test_presses_become_actions_on_your_next_free_turn(self):
        g = self.game()
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, list(mega.teams[g.theirs].spec))], seed=1)
        view = g.battle.view(0)
        self.assertEqual(g.act(view), FAST)            # nothing pressed: auto attack, a fast move
        g.press({"do": "charged", "i": 0})             # no energy yet: dropped
        self.assertEqual(g.act(view), FAST)
        view.mon.energy = 100
        g.press({"do": "charged", "i": 1})
        self.assertEqual(g.act(view), CHARGED(1))
        g.press({"do": "switch", "i": 2})
        self.assertEqual(g.act(view), SWITCH(2))
        g.battle.sides[0].switch_timer = 10
        g.press({"do": "switch", "i": 1})               # the switch timer isn't ready
        self.assertEqual(g.act(view), FAST)

    def test_a_finished_battle_is_saved_and_replays_exactly(self):
        import tempfile
        from pathlib import Path
        from mango_pomdp.opponent_model import SWITCH_F, THROW
        from mango_pomdp.timeline import render
        from experiments.arena import load_battles, replay
        from experiments.opponent_model import arena_cases
        d = Path(tempfile.mkdtemp())
        g = self.game(opponent="planner-list", rollouts=4, battles=d)
        g.run()
        (rec,) = load_battles(d)
        self.assertEqual(rec["seed"], g.seed)
        b = replay(mega, rec)
        self.assertEqual(render(b, ("You", "Them")), g.result["timeline"])
        self.assertEqual({0: "you", 1: "them", -1: "tie"}[b.winner], rec["winner"])
        rows = arena_cases(mega, [rec], sides=(1,))   # the bot's decisions
        kinds = {r[1] for r in rows}
        self.assertTrue({"throw", "switch"} <= kinds, kinds)
        for r in rows:
            if r[1] == "throw":
                self.assertEqual(len(r[2]), len(THROW))
            if r[1] == "switch":
                self.assertEqual(len(r[2]), len(SWITCH_F))
        self.assertTrue(arena_cases(mega, [rec], sides=(0,)))   # yours
        with self.assertRaises(ValueError):   # saved under the earlier move order: refused
            replay(mega, {**rec, "rules": 1})

    def test_you_can_pick_your_own_moves_from_the_movepool(self):
        from experiments.arena import custom_spec, movepool
        g = self.game()
        spec = mega.teams[g.mine].spec
        picks = []
        for sid, fast, charged in spec:
            fasts, chargeds = movepool(mega, sid)
            picks.append([fasts[-1], [c for c in chargeds if c not in charged][:1] + [charged[0]]])
        ours = custom_spec(mega, spec, picks)
        self.assertEqual([(sid, f, list(cs)) for sid, f, cs in ours], [(sid, p[0], p[1]) for (sid, _, _), p in zip(spec, picks)])
        game = self.game(spec=ours)
        self.assertTrue(game.custom)
        self.assertEqual(game.ours[0][1], picks[0][0])   # lead 1: the first Pokémon, with your fast move
        self.assertFalse(self.game(spec=list(spec)).custom)
        bad = [list(p) for p in picks]
        bad[0] = ["NOT_A_MOVE", bad[0][1]]
        with self.assertRaises(ValueError):
            custom_spec(mega, spec, bad)
        same = [list(p) for p in picks]
        same[1] = [same[1][0], [same[1][1][0], same[1][1][0]]]
        with self.assertRaises(ValueError):
            custom_spec(mega, spec, same)

    def test_you_can_build_your_own_team(self):
        from experiments.arena import Arena, own_team
        setup = Arena(mega, TeamPrior(mega), log=None, battles=None).setup()
        low = sorted(mega.species.values(), key=lambda sp: -sp.rank)   # far from any list
        picks, dex = [], set()
        for sp in low:
            if sp.dex not in dex and sp.id in setup["species"]:
                d = setup["species"][sp.id]["moveset"]
                picks.append([sp.id, d[0], d[1]])
                dex.add(sp.dex)
            if len(picks) == 3:
                break
        team = own_team(mega, picks)
        self.assertEqual([t[0] for t in team], [p[0] for p in picks])
        g = self.game(opponent="planner-list", rollouts=4)
        g = type(g)(mega, TeamPrior(mega), None, g.theirs, opponent="planner-list", rollouts=4, mode="realtime",
                    shield_secs=0, replace_secs=0, log=None, battles=None, pace=False, spec=team, seed=2)
        self.assertTrue(g.custom)
        self.assertEqual(g.you_label, "own")
        g.run()
        self.assertEqual(g.phase, "over", g.error)
        shadowed = [s for s in mega.species.values() if s.id.endswith("_shadow") and s.id[:-7] in mega.species][0]
        base = mega.species[shadowed.id[:-7]]
        twins = [[x.id, x.moveset[0], list(x.moveset[1:])] for x in (base, shadowed)] + [picks[0]]
        with self.assertRaises(ValueError):   # a Pokémon and its shadow are the same species
            own_team(mega, twins)
        with self.assertRaises(ValueError):
            own_team(mega, picks[:2])
        with self.assertRaises(ValueError):
            own_team(mega, [["missingno", "X", ["Y"]]] + picks[:2])

    def test_a_listed_pokemon_can_be_made_shadow_if_the_data_has_that_form(self):
        from experiments.arena import Arena, listed_team, twin
        pool = mega.team_pool("pvpoke")
        k, i = next((k, i) for k in pool for i, (sid, _, _) in enumerate(mega.teams[k].spec) if twin(mega, sid))
        spec = mega.teams[k].spec
        sid = spec[i][0]
        other = twin(mega, sid)
        self.assertEqual(twin(mega, other), sid)
        setup = Arena(mega, TeamPrior(mega), log=None, battles=None).setup()
        self.assertEqual(setup["species"][sid]["twin"], other)
        d = setup["species"][other]["moveset"]
        team = [[s, f, list(cs)] for s, f, cs in spec]
        team[i] = [other, d[0], d[1]]
        ours = listed_team(mega, spec, team)
        self.assertEqual(ours[i][0], other)
        g = type(self.game())(mega, TeamPrior(mega), k, pool[0] if pool[0] != k else pool[1], spec=ours,
                              mode="realtime", log=None, battles=None, pace=False)
        self.assertTrue(g.custom)
        b = Battle([build_team(mega, g.ours), build_team(mega, list(mega.teams[g.theirs].spec))], seed=1)
        mon = next(m for m in b.sides[0].mons if m.species.id == other)
        regular, shadow = (mega.species[sid], mega.species[other]) if other.endswith("_shadow") else \
            (mega.species[other], mega.species[sid])
        self.assertGreater(shadow.atk, regular.atk)   # shadows hit harder
        self.assertLess(shadow.def_, regular.def_)    # and take more
        self.assertEqual(mon.species.id, other)
        stranger = next(s for s in mega.species if s not in (sid, other) and all(m for m in setup["species"].get(s, {}).get("fast", [])))
        bad = [list(t) for t in team]
        bad[i] = [stranger, setup["species"][stranger]["moveset"][0], setup["species"][stranger]["moveset"][1]]
        with self.assertRaises(ValueError):   # only the same Pokémon's other form
            listed_team(mega, spec, bad)

    def test_mango_info_shows_their_likely_moves_and_how_far_off_they_are(self):
        g = self.game()
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, list(mega.teams[g.theirs].spec))], seed=1)
        view = g.battle.view(0)
        sp = view.foe_species
        likely = g._likely(view)
        self.assertEqual(likely["energy"], 0)
        # Nothing seen: the moveset it runs most on PvPoke's top teams (where their team comes from).
        weights = {}
        for team in mega.teams:
            for sid, f, cs in team.spec:
                if team.source == "pvpoke" and sid == sp.id:
                    weights[f, cs] = weights.get((f, cs), 0) + max(team.usage, 1e-4)
        f0, cs0 = max(weights, key=weights.get)
        self.assertEqual(likely["fast"]["name"], mega.moves[f0].name)
        self.assertFalse(likely["fast"]["seen"])
        self.assertEqual([c["name"] for c in likely["charged"]], [mega.moves[m].name for m in cs0])
        fast = mega.moves[f0]
        for c in likely["charged"]:
            self.assertFalse(c["ready"])
            self.assertEqual(c["fast"], -(-c["energy"] // fast.energy_gain))
            self.assertEqual(c["turns"], c["fast"] * fast.turns)
        g.counter.energy[sp.id] = 100
        self.assertTrue(all(c["ready"] and c["fast"] == 0 for c in g._likely(view)["charged"]))
        self.assertIsNone(self.game(info=False)._snap(view)["foe"]["likely"])

    def test_a_forfeit_is_a_saved_loss_that_replays(self):
        import tempfile
        import time
        from pathlib import Path
        from experiments.arena import load_battles, record, replay
        d = Path(tempfile.mkdtemp())
        g = self.game(mode="turns", step_secs=0.001, pace=True, battles=d, log=d / "games.jsonl")
        th = g.start_thread()
        asks = 0
        deadline = time.time() + 30
        while asks < 6 and time.time() < deadline:   # play a few turns, then give up
            st = g.state()
            if st.get("prompt"):
                p = st["prompt"]
                g.press({"do": "shield", "on": False} if p["kind"] == "shield"
                        else {"do": "replace", "i": p["options"][0]["i"]})
            elif st.get("choosing") and st.get("ask", 0) > asks:
                asks = st["ask"]
                g.press({"do": "fast"})
            time.sleep(0.001)
        g.press({"do": "forfeit"})
        th.join(10)
        st = g.state()
        self.assertEqual(st["phase"], "over", st["error"])
        self.assertTrue(st["result"]["forfeit"])
        self.assertEqual(st["result"]["winner"], "them")
        (rec,) = load_battles(d)
        self.assertTrue(rec["forfeit"])
        self.assertEqual(replay(mega, rec).turn, rec["turns"])
        (row,) = record(d / "games.jsonl")
        self.assertEqual((row["games"], row["losses"]), (1, 1))

    def test_the_shield_prompt_hides_which_move_is_coming(self):
        import json
        g = self.game()
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, list(mega.teams[g.theirs].spec))], seed=1)
        view = g.battle.view(0)
        sp = view.foe_species
        likely = g._likely_moves(view)[2]
        prompt = g._shield_prompt(view)
        self.assertFalse({"move", "type", "damage"} & set(prompt))
        # Nothing counted yet: it could be either of the moves ManGo expects.
        self.assertEqual([c["name"] for c in prompt["could_be"]], [m.name for m in likely])
        cheap = min(likely, key=lambda m: m.energy)
        g.counter.energy[sp.id] = cheap.energy
        if max(m.energy for m in likely) > cheap.energy:   # only the one they can afford
            self.assertEqual([c["name"] for c in g._shield_prompt(view)["could_be"]], [cheap.name])
        thrown = likely[0]
        for real in [m for m, _ in sp.charged_usage if m in mega.moves and m not in [x.id for x in likely]][:1]:
            # A move ManGo doesn't expect: the prompt can't name it.
            self.assertNotIn(mega.moves[real].name, json.dumps(g._shield_prompt(view)))
        self.assertNotIn("could_be", self.game(info=False)._shield_prompt(view))
        self.assertTrue(thrown.name)

    def test_new_rules_delete_the_records_from_earlier_ones(self):
        import json
        import tempfile
        from pathlib import Path
        from experiments.arena import RULES, load_battles, purge_old_rules, record
        d = Path(tempfile.mkdtemp())
        log, battles = d / "games.jsonl", d / "battles"
        for seed in (3, 4):
            self.game(opponent="baiter", seed=seed, log=log, battles=battles).run()
        old = load_battles(battles)[0]
        (battles / "old.json").write_text(json.dumps({**old, "rules": RULES - 1}))
        with log.open("a") as f:
            f.write(json.dumps({"opponent": "baiter", "winner": "you"}) + "\n")   # no rules: the first ones
        games = lambda: sum(r["games"] for r in record(log) if r["team"] != "all teams")   # noqa: E731
        self.assertEqual(games(), 3)
        self.assertEqual(purge_old_rules(log, battles), (1, 1))
        self.assertEqual(len(load_battles(battles)), 2)
        self.assertEqual(games(), 2)
        self.assertEqual(purge_old_rules(log, battles), (0, 0))   # nothing left to delete

    def test_a_listed_cramorant_is_expected_to_run_dive_not_pvpokes_surf(self):
        # PvPoke's moveset for Cramorant is Surf and Fly (45 energy: 6 Pecks), but on its top teams it
        # runs Dive (40: 5 Pecks), which is what came at you.
        from experiments.arena import Game
        pool = mega.team_pool("pvpoke")
        k = next(k for k in pool if any(sid == "cramorant" and "DIVE" in cs for sid, _, cs in mega.teams[k].spec))
        mine = next(x for x in pool if x != k)
        g = Game(mega, TeamPrior(mega), mine, k, mode="realtime", log=None, battles=None, pace=False)
        spec = list(mega.teams[k].spec)
        spec = [m for m in spec if m[0] == "cramorant"] + [m for m in spec if m[0] != "cramorant"]   # it leads
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, spec)], seed=1)
        charged = g._likely(g.battle.view(0))["charged"]
        self.assertIn("Dive", [c["name"] for c in charged])
        dive = next(c for c in charged if c["name"] == "Dive")
        peck = mega.moves["PECK"]
        self.assertEqual(dive["fast"], -(-40 // peck.energy_gain))

    def test_a_hangry_morpekos_aura_wheel_shows_as_dark(self):
        # Its first Aura Wheel is Electric; every charged move it throws flips its form, and Aura
        # Wheel with it. The screen shows the form, so ManGo's info, the shield prompt and the log follow.
        from experiments.arena import Game
        from mango_pomdp.battle import Event
        pool = mega.team_pool("pvpoke")
        k = next(k for k in pool if "morpeko_full_belly" in mega.teams[k].species)
        mine = next(x for x in pool if x != k and "morpeko_full_belly" not in mega.teams[x].species)
        g = Game(mega, TeamPrior(mega), mine, k, mode="realtime", log=None, battles=None, pace=False)
        spec = list(mega.teams[k].spec)
        spec = [m for m in spec if m[0] == "morpeko_full_belly"] + [m for m in spec if m[0] != "morpeko_full_belly"]
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, spec)], seed=1)
        aura = lambda: {c["name"]: c["type"] for c in g._likely(g.battle.view(0))["charged"]}["Aura Wheel"]  # noqa: E731
        self.assertEqual(aura(), "electric")
        g.battle.sides[1].mon.set_form("hangry")
        self.assertEqual(aura(), "dark")
        self.assertEqual({m.type for m in g._could_be(g.battle.view(0)) if m.name == "Aura Wheel"}, {"dark"})
        e = Event(5, 1, "charged", "morpeko_full_belly", mega.moves["AURA_WHEEL_ELECTRIC"],
                  {"shielded": False, "disguise": False, "damage": 50, "type": "dark",
                   "target": g.battle.sides[0].mon.species.id})
        self.assertEqual((g._line(e)["type"], g._mark(e)["type"]), ("dark", "dark"))

    def test_the_record_is_kept_by_the_team_you_played(self):
        import tempfile
        from pathlib import Path
        from experiments.arena import record
        log = Path(tempfile.mkdtemp()) / "games.jsonl"
        for seed, mine in ((3, 24), (4, 24), (5, 25)):
            g = self.game(seed=seed, log=log)
            g = type(g)(mega, TeamPrior(mega), mega.team_pool("pvpoke")[mine], g.theirs, opponent="baiter",
                        mode="realtime", shield_secs=0, replace_secs=0, seed=seed, log=log, battles=None, pace=False)
            g.run()
            self.assertEqual(g.result["record"]["opponent"], "baiter")
        rows = record(log, mega)
        by = {r["team"]: r["games"] for r in rows}
        self.assertEqual(by.pop("all teams"), 3)
        self.assertEqual(sorted(by.values()), [1, 2])
        self.assertTrue(all("/" in team for team in by))   # shown by its Pokémon

    def test_the_page_says_who_won_a_cmp_tie(self):
        from mango_pomdp.battle import Event
        g = self.game()
        e = Event(5, 1, "charged", "medicham", mega.moves["ICE_PUNCH"],
                  {"shielded": False, "disguise": False, "damage": 30, "target": "swampert",
                   "cmp": "first", "cmp_by": "attack", "cmp_canceled": "HYDRO_CANNON"})
        text = g._line(e)["text"]
        self.assertTrue(text.startswith("CMP: both threw at once and their Medicham went first (higher attack)"))
        self.assertIn("Your Swampert's Hydro Cannon never went off", text)

    def test_the_faint_line_says_what_knocked_it_out(self):
        from mango_pomdp.battle import Event
        g = self.game()
        hit = Event(7, 1, "charged", "medicham", mega.moves["ICE_PUNCH"],
                    {"shielded": False, "disguise": False, "damage": 40, "target": "swampert", "target_hp": 35})
        g._line(hit)
        self.assertEqual(g._line(Event(7, 0, "faint", "swampert"))["text"],
                         "Your Swampert fainted, knocked out by their Medicham's Ice Punch")
        self.assertEqual(g._line(Event(9, 0, "faint", "azumarill"))["text"], "Your Azumarill fainted")

    def test_the_shield_prompt_says_whether_they_shielded_yours_when_you_won_cmp(self):
        from mango_pomdp.battle import Event
        g = self.game()
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, list(mega.teams[g.theirs].spec))], seed=1)
        yours, theirs = g.battle.sides[0].mon.charged[0], g.battle.sides[1].mon.charged[0]
        g.battle.tie = {"order": [(0, yours.id), (1, theirs.id)], "by": "attack"}
        for shielded, result in ((True, "shielded"), (False, 42)):
            g.battle.log.append(Event(g.battle.turn, 0, "charged", g.battle.sides[0].mon.species.id, yours,
                                      {"shielded": shielded, "disguise": False, "damage": 1 if shielded else 42}))
            self.assertEqual(g._shield_prompt(g.battle.view(0))["cmp"]["result"], result)

    def test_the_shield_prompt_says_who_won_a_cmp_tie(self):
        g = self.game()
        g.battle = Battle([build_team(mega, g.ours), build_team(mega, list(mega.teams[g.theirs].spec))], seed=1)
        yours = g.battle.sides[0].mon.charged[0]
        theirs = g.battle.sides[1].mon.charged[0]
        g.battle.tie = {"order": [(1, theirs.id), (0, yours.id)], "by": "attack"}
        p = g._shield_prompt(g.battle.view(0))
        self.assertEqual({k: p["cmp"][k] for k in ("first", "why", "yours")},
                         {"first": "them", "why": "higher attack", "yours": yours.name})
        self.assertNotIn(theirs.name, str(p["cmp"]))   # never which move theirs is
        hit = damage(yours, g.battle.sides[0].mon.species, g.battle.sides[1].mon.species)
        self.assertEqual(p["cmp"]["damage"], hit)   # what yours would do, if you survive theirs
        g.battle.sides[1].mon.hp = hit
        self.assertTrue(g._shield_prompt(g.battle.view(0))["cmp"]["ko"])
        g.battle.tie = {"order": [(0, yours.id), (1, theirs.id)], "by": "coin flip"}
        self.assertEqual(g._shield_prompt(g.battle.view(0))["cmp"]["first"], "you")
        g.battle.tie = None
        self.assertNotIn("cmp", g._shield_prompt(g.battle.view(0)))

    def test_your_record_is_kept_for_each_bot_and_starts_over_with_new_bots(self):
        import json
        import tempfile
        from pathlib import Path
        from experiments.arena import BOTS, OPPONENTS, bot_record, load_battles, purge_old_rules
        d = Path(tempfile.mkdtemp())
        log, battles = d / "games.jsonl", d / "battles"
        for seed, opp in ((3, "baiter"), (4, "baiter"), (5, "nuker")):
            g = self.game(opponent=opp, seed=seed, log=log, battles=battles)
            g.run()
        self.assertEqual(g.result["bot_record"]["games"], 1)   # the result shows it against this bot
        games = lambda: {r["opponent"]: r["games"] for r in bot_record(log)}   # noqa: E731
        self.assertEqual(set(games()), {k for k in OPPONENTS if k != "blind"})   # every bot, played or not
        self.assertEqual((games()["baiter"], games()["nuker"], games()["planner-list"]), (2, 1, 0))
        first = json.loads(log.read_text().splitlines()[0])
        self.assertEqual(first["bots"], BOTS)
        with log.open("a") as f:
            f.write(json.dumps({**first, "bots": BOTS - 1}) + "\n")   # a game against earlier bots
        self.assertEqual(games()["baiter"], 3)
        self.assertEqual(purge_old_rules(log, battles), (0, 1))   # it goes from the record
        self.assertEqual(games()["baiter"], 2)
        self.assertEqual(len(load_battles(battles)), 3)           # the battles stay: they replay the same

    def test_turn_by_turn_a_fast_move_locks_you_out_for_its_whole_length(self):
        import threading
        import time
        g = self.game(mode="turns", step_secs=0.005, pace=True)
        mine = [m for m in mega.teams[g.mine].spec]
        long_fast = max(mega.moves[f].turns for _, f, _ in mine)
        self.assertGreater(long_fast, 1, "the test team needs a fast move longer than one turn")
        g.press({"do": "charged", "i": 0})              # not being asked: ignored
        g.press({"do": "fast"})
        self.assertIsNone(g.intent)
        th = g.start_thread()
        asked, presses_while_locked = [], 0
        deadline = time.time() + 60
        while th.is_alive() and time.time() < deadline:
            st = g.state()
            if st.get("prompt"):                         # turn by turn, prompts wait for an answer
                p = st["prompt"]
                g.press({"do": "shield", "on": False} if p["kind"] == "shield"
                        else {"do": "replace", "i": p["options"][0]["i"]})
            elif st.get("choosing") and st.get("ask", 0) > len(asked):
                me = st["me"]
                asked.append((st["turn"], me["busy"]))
                mon = me["mons"][me["active"]]
                g.press({"do": "fast"} if len(asked) % 4 else {"do": "wait"})
                if mon["energy"] >= mon["charged"][0]["energy"] and len(asked) % 3 == 0:
                    g.press({"do": "charged", "i": 0})
            elif st.get("phase") == "play" and not st.get("choosing"):
                g.press({"do": "charged", "i": 1})       # mid fast move or between turns: must not count
                with g.cv:
                    if not g.choosing:
                        self.assertIsNone(g.intent)
                        presses_while_locked += 1
            time.sleep(0.001)
        th.join(5)
        st = g.state()
        self.assertEqual(st["phase"], "over", st["error"])
        self.assertTrue(asked)
        self.assertTrue(all(busy == 0 for _, busy in asked))   # only asked when free
        # Turns you weren't asked about: your fast moves running (plus the opponent's charged moves).
        self.assertLess(len(asked), g.battle.turn)
        self.assertGreater(presses_while_locked, 0)
        self.assertTrue(any(m["k"] == "fast" and m["s"] == 0 and m["t1"] > m["t0"] for m in st["marks"]))


class _Replayed:
    """Gives a list of answers back in order. For your side, it skips the questions WebGame answers
    itself (a shield when Disguise takes the hit, a pick with one Pokémon left)."""

    def __init__(self, answers, yours=False):
        self.answers, self.k, self.yours = answers, 0, yours

    def _next(self):
        self.k += 1
        return self.answers[self.k - 1]

    def act(self, view):
        return self._next()

    def shield(self, view, move):
        return False if self.yours and view.mon.form == "disguised" else self._next()

    def replace(self, view):
        bench = view.me.bench()
        return bench[0] if self.yours and len(bench) == 1 else self._next()


class WebArenaTests(unittest.TestCase):
    """The arena run by a browser (experiments.arena_web): no threads, and a turn played again from
    a copy once you've answered what the engine asked in the middle of it."""

    def setUp(self):
        gamedata.use("mega_great_league")

    def tearDown(self):
        gamedata.use("great_league")

    def test_turns_played_again_give_the_battle_played_straight_through(self):
        import tempfile
        from pathlib import Path
        from experiments.arena_web import OPPONENT, WebArena, play_scripted
        arena = WebArena(Path(tempfile.mkdtemp()) / "games.jsonl")
        setup = arena.setup([])
        self.assertEqual([o["value"] for o in setup["opponents"]], [OPPONENT, "pomcp-rt"])
        self.assertEqual((setup["mine"], setup["faced"]), ([], []))   # none of your recorded teams
        for mode, seed, asked in (("turns", 1, "baiter"), ("realtime", 2, "baiter"), ("realtime", 3, "pomcp-rt")):
            s = play_scripted(arena, {"you": setup["pvpoke"][3]["value"], "them": "random-pvpoke", "mode": mode,
                                      "rollouts": 2, "opponent": asked}, seed=seed, trace=True)
            self.assertEqual(s["phase"], "over", s.get("error"))
            game = arena.game
            self.assertEqual(game.opponent, "pomcp-rt" if asked == "pomcp-rt" else OPPONENT)   # ours, whatever else is asked
            yours = [a for answers, _ in game.trace for a in answers]
            bots = [a for _, calls in game.trace for a in calls]
            self.assertTrue(any(isinstance(a, bool) for a in yours))   # a shield: the bot's move that turn was given again
            mine, theirs = _Replayed(yours, yours=True), _Replayed(bots)
            b = Battle([build_team(mega, game.ours), build_team(mega, list(mega.teams[game.theirs].spec))], seed=game.seed)
            b.play([mine, theirs])
            done = game.committed
            self.assertEqual((b.winner, b.turn, b.clock), (done.winner, done.turn, done.clock))
            self.assertEqual([[(m.hp, m.energy) for m in side.mons] for side in b.sides],
                             [[(m.hp, m.energy) for m in side.mons] for side in done.sides])
            self.assertEqual((mine.k, theirs.k), (len(yours), len(bots)))
        self.assertEqual({r["opponent"]: r["games"] for r in arena.setup(arena.rows())["bots"]},
                         {OPPONENT: 2, "pomcp-rt": 1})


class RecordedBattleTests(unittest.TestCase):
    """Habits from a made-up Battle Turns folder (the real one stays local)."""

    def test_stream_views_share_their_result(self):
        from mango_pomdp.battle_turns import fill_paired_results, partner
        self.assertEqual(partner("battle-gdansk-g03648-L#1"), "battle-gdansk-g03648-R#1")
        self.assertEqual(partner("battle-gdansk-g03648-R#2"), "battle-gdansk-g03648-L#2")
        self.assertIsNone(partner("battle-2026-10-23-132243#1"))
        rows = [{"battle_id": "battle-g1-L#1", "result": ""}, {"battle_id": "battle-g1-R#1", "result": "won"},
                {"battle_id": "battle-g2-L#1", "result": ""}, {"battle_id": "battle-2026-10-23#1", "result": ""}]
        fill_paired_results(rows)
        self.assertEqual([r["result"] for r in rows], ["lost", "won", "", ""])
        both = [{"battle_id": "battle-g3-L#1", "result": "won"}, {"battle_id": "battle-g3-R#1", "result": "won"}]
        fill_paired_results(both)
        self.assertEqual([r["result"] for r in both], ["", ""])

    def test_stream_view_that_misnames_a_pokemon_is_set_aside(self):
        from mango_pomdp.battle_turns import disagrees_with_owner
        cols = {f"{s}_{k}": "" for s in ("you", "them") for k in (1, 2, 3)}
        left = {**cols, "battle_id": "battle-g1-L#1", "you_1": "ninetales_alolan", "them_1": "empoleon"}
        right = {**cols, "battle_id": "battle-g1-R#1", "you_1": "empoleon", "them_1": "ninetales_shadow"}
        by_id = {r["battle_id"]: r for r in (left, right)}
        self.assertFalse(disagrees_with_owner(left, by_id))
        self.assertTrue(disagrees_with_owner(right, by_id))
        right["them_1"] = "carbink"   # a different species: either could be the misread
        self.assertFalse(disagrees_with_owner(right, by_id))

    def folder(self):
        import tempfile
        from pathlib import Path
        d = Path(tempfile.mkdtemp())
        cols = ["battle_id", "result"] + [f"{s}_{k}{x}" for s in ("you", "them") for k in (1, 2, 3)
                                           for x in ("", "_fast", "_charged")]
        row = dict.fromkeys(cols, "")
        row.update(battle_id="b#1", result="lost", you_1="medicham", you_1_fast="COUNTER",
                   you_1_charged="ICE_PUNCH;DYNAMIC_PUNCH", them_1="azumarill", them_1_fast="BUBBLE",
                   them_1_charged="ICE_BEAM;PLAY_ROUGH")
        with (d / "battles.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, cols)
            w.writeheader()
            w.writerow(row)
        turns = [  # turn, you_shields, them_shields, you_action, them_action, their energy after
            (0, 2, 2, "", "charged:ICE_BEAM", 0),                          # thrown at 55, while you had 2
            (1, 2, 1, "charged:ICE_PUNCH(shielded)", "shield", 0),          # they shielded at full HP
            (2, 2, 1, "charged:DYNAMIC_PUNCH", "", 0),                      # with one left, they didn't
        ]
        with (d / "turns.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["battle_id", "turn", "you_active", "them_active", "you_1", "you_1_energy", "them_1",
                        "them_1_energy", "you_shields", "them_shields", "you_action", "them_action", "charged_first"])
            for t, ys, ts, ya, ta, e in turns:
                w.writerow(["b#1", t, "medicham", "azumarill", "medicham", 0, "azumarill", e, ys, ts, ya, ta, ""])
        return d

    def test_decisions_are_kept_with_their_context(self):
        from mango_pomdp.battle_turns import load as load_turns
        b = load_turns(gd, self.folder())[0]
        self.assertEqual(b.you[0], ("medicham", "COUNTER", ("ICE_PUNCH", "DYNAMIC_PUNCH")))
        first, second = b.shields
        self.assertEqual((first.move, first.shields, first.faced, first.shielded, first.hp),
                         ("ICE_PUNCH", (2, 2), 0, True, 1.0))
        self.assertEqual((second.move, second.shields, second.faced, second.shielded), ("DYNAMIC_PUNCH", (1, 2), 1, False))
        throw = next(c for c in b.throws if c.choice)
        self.assertEqual((throw.choice, throw.energy, throw.shields), ("ICE_BEAM", 55, (2, 2)))

    def test_their_switches_and_replacements_are_kept(self):
        import tempfile
        from pathlib import Path
        from mango_pomdp.battle_turns import ReplaceCase, SwitchCase, battle_at, load as load_turns
        d = Path(tempfile.mkdtemp())
        cols = ["battle_id", "result"] + [f"{s}_{k}{x}" for s in ("you", "them") for k in (1, 2, 3)
                                           for x in ("", "_fast", "_charged")]
        row = dict.fromkeys(cols, "")
        row.update(battle_id="b#2", result="won", you_1="medicham", you_1_fast="COUNTER",
                   you_1_charged="ICE_PUNCH;DYNAMIC_PUNCH", them_1="azumarill", them_2="registeel", them_3="skarmory")
        with (d / "battles.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, cols)
            w.writeheader()
            w.writerow(row)
        turns = [  # turn, them_active, them_action
            (0, "azumarill", ""),                   # free, could switch, stayed
            (1, "registeel", "switch:registeel"),   # switched
            (2, "registeel", ""),                   # the switch timer is running: no case
            (3, "registeel", "faint"),
            (4, "azumarill", "switch:azumarill"),   # a replacement, not a switch
        ]
        with (d / "turns.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["battle_id", "turn", "you_active", "them_active", "you_shields", "them_shields",
                        "you_action", "them_action", "charged_first"])
            for t, active, action in turns:
                w.writerow(["b#2", t, "medicham", active, 2, 2, "", action, ""])
        rb = load_turns(gd, d)[0]
        self.assertEqual(rb.switches, [SwitchCase(0, "azumarill", ""), SwitchCase(1, "azumarill", "registeel")])
        self.assertEqual(rb.replaces, [ReplaceCase(4, "registeel", "azumarill")])
        b = battle_at(gd, rb, 2, free="them")
        self.assertEqual((b.sides[1].mon.species.id, b.sides[1].entered, b.sides[1].switch_timer > 0),
                         ("registeel", 1, True))

    def test_missed_faints_are_filled_in_and_hp_reaches_zero_when_they_faint(self):
        import tempfile
        from pathlib import Path
        from mango_pomdp.battle_turns import load as load_turns
        d = Path(tempfile.mkdtemp())
        cols = ["battle_id", "result"] + [f"{s}_{k}{x}" for s in ("you", "them") for k in (1, 2, 3)
                                           for x in ("", "_fast", "_charged")]
        row = dict.fromkeys(cols, "")
        row.update(battle_id="b#3", result="won", you_1="medicham", you_1_fast="COUNTER",
                   you_1_charged="ICE_PUNCH;DYNAMIC_PUNCH", them_1="azumarill", them_2="registeel", them_3="skarmory")
        with (d / "battles.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, cols)
            w.writeheader()
            w.writerow(row)
        # Their Azumarill takes three Counters and goes, with no faint recorded: the "(0 turns)" switch
        # without a charged move before it was a replacement. Registeel then faints, recorded, after
        # one Counter (it really had less HP than the formula says, or a hit was missed). Skarmory's
        # faint, the last, isn't recorded: they lost, so it fainted then.
        turns = [(0, "azumarill", "fast:COUNTER", ""), (1, "azumarill", "fast:COUNTER", ""),
                 (2, "azumarill", "fast:COUNTER", ""), (3, "registeel", "", "switch:registeel(0 turns)"),
                 (4, "registeel", "fast:COUNTER", "faint"), (5, "skarmory", "", "switch:skarmory(0 turns)"),
                 (6, "skarmory", "fast:COUNTER", "")]
        with (d / "turns.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["battle_id", "turn", "you_active", "them_active", "you_shields", "them_shields",
                        "you_action", "them_action", "charged_first"])
            for t, active, mine, theirs in turns:
                w.writerow(["b#3", t, "medicham", active, 2, 2, mine, theirs, ""])
        rb = load_turns(gd, d)[0]
        self.assertEqual(rb.inferred, [(3, "them", "azumarill")])
        self.assertTrue(rb.complete)
        snap = rb.snapshots[4]
        self.assertEqual(snap["mons"]["them"]["azumarill"][0], 0)
        self.assertGreater(snap["mons"]["them"]["registeel"][0], 0)   # in, and alive, until its faint
        self.assertEqual(rb.scale["them", "registeel"], 2.0)          # a single Counter: scaled up, to the cap
        self.assertEqual(rb.scale["them", "azumarill"],
                         min(2.0, max(0.5, gd.species["azumarill"].hp / rb.dealt_at_faint["them", "azumarill"])))

    def test_a_pokemon_that_comes_back_did_not_faint(self):
        import tempfile
        from pathlib import Path
        from mango_pomdp.battle_turns import load as load_turns
        d = Path(tempfile.mkdtemp())
        cols = ["battle_id", "result"] + [f"{s}_{k}{x}" for s in ("you", "them") for k in (1, 2, 3)
                                           for x in ("", "_fast", "_charged")]
        row = dict.fromkeys(cols, "")
        row.update(battle_id="b#4", result="", you_1="medicham", them_1="azumarill", them_2="registeel",
                   them_3="skarmory")
        with (d / "battles.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, cols)
            w.writeheader()
            w.writerow(row)
        turns = [(0, "azumarill", ""), (1, "registeel", "switch:registeel(0 turns)")] + \
            [(t, "registeel", "") for t in range(2, 9)] + [(9, "azumarill", "switch:azumarill(1 turn)")]   # back
        with (d / "turns.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["battle_id", "turn", "you_active", "them_active", "you_shields", "them_shields",
                        "you_action", "them_action", "charged_first"])
            for t, active, theirs in turns:
                w.writerow(["b#4", t, "medicham", active, 2, 2, "", theirs, ""])
        rb = load_turns(gd, d)[0]
        self.assertEqual(rb.inferred, [])
        self.assertGreater(rb.snapshots[9]["mons"]["them"]["azumarill"][0], 0)

    def test_context_opponent_copies_only_matching_situations(self):
        from mango_pomdp.battle_turns import ContextOpponent, load as load_turns
        rec = load_turns(gd, self.folder())[0]
        b = Battle([[mon("medicham", fast="COUNTER", charged=["ICE_PUNCH", "DYNAMIC_PUNCH"])],
                    [mon("azumarill", fast="BUBBLE", charged=["ICE_BEAM", "PLAY_ROUGH"])]], seed=0)
        opp = ContextOpponent(Scripted(shields=False), rec)
        view = b.view(1)
        ice_punch = b.sides[0].mon.charged[0]
        self.assertTrue(opp.shield(view, ice_punch))          # same situation as turn 1: they shielded
        opp.faced["azumarill"] = 3
        self.assertFalse(opp.shield(view, ice_punch))         # a different history: the planner decides
        b.sides[1].mon.energy = 55
        self.assertEqual(opp.act(view), CHARGED(0))           # Ice Beam at 55, as they did
        b.sides[0].shields = 0
        self.assertEqual(opp.act(view), FAST)                 # no recorded case with you out of shields


class OpponentModelTests(unittest.TestCase):
    """The learned opponent, on made-up weights (the fitted model stays local)."""

    def battle(self):
        return Battle([[mon("medicham", fast="COUNTER", charged=["ICE_PUNCH", "DYNAMIC_PUNCH"]), mon("azumarill")],
                       [mon("azumarill", fast="BUBBLE", charged=["ICE_BEAM", "PLAY_ROUGH"]), mon("medicham")]], seed=0)

    def model(self, shield=0.0, cheap=0.0, big=0.0):
        from mango_pomdp.opponent_model import SHIELD, THROW, OpponentModel
        return OpponentModel([shield] + [0.0] * (len(SHIELD) - 1),
                             [[0.0] * len(THROW), [cheap] + [0.0] * (len(THROW) - 1), [big] + [0.0] * (len(THROW) - 1)])

    def test_history_is_counted_as_charged_moves_land(self):
        b = self.battle()
        ice_punch = b.sides[0].mon.charged[0]
        b.sides[0].mon.energy = 100
        b.land_charged(0, ice_punch, [Scripted(), Scripted()], shield=True)
        self.assertEqual((b.sides[0].mon.thrown, b.sides[1].mon.taken), (1, 1))
        self.assertTrue(b.sides[0].last_shielded)         # their throw was shielded
        self.assertTrue(b.sides[1].shielded_last)         # we shielded the last one we could
        self.assertIsNone(b.sides[1].last_shielded)
        c = b.clone()
        self.assertEqual((c.sides[0].mon.thrown, c.sides[0].last_shielded, c.sides[1].shielded_last), (1, True, True))

    def test_features_read_the_situation(self):
        from mango_pomdp.opponent_model import SHIELD, THROW, allowed_throws, cheap_big, features_shield, features_throw
        b = self.battle()
        dynamic = b.sides[0].mon.charged[1]
        x = dict(zip(SHIELD, features_shield(b, 1, dynamic)))
        self.assertEqual(len(x), len(SHIELD))
        self.assertEqual((x["bias"], x["hp"], x["shields"], x["left"]), (1.0, 1.0, 1.0, 2 / 3))   # 2 of 3
        self.assertEqual(x["is their cheaper move"], 0.0)   # Dynamic Punch costs more than Ice Punch
        self.assertEqual(x["shielded last one"], 0.5)       # no history yet
        b.sides[1].mon.hp = 1
        self.assertEqual(dict(zip(SHIELD, features_shield(b, 1, dynamic)))["knocks out"], 1.0)
        b.sides[1].mon.energy = 100
        x = dict(zip(THROW, features_throw(b, 1)))
        self.assertEqual(len(x), len(THROW))
        self.assertEqual((x["big move ready"], x["big knocks out"]), (1.0, 0.0))   # azumarill's 1 HP, medicham's full
        mon_ = b.sides[1].mon
        self.assertEqual([mon_.charged[i].id for i in cheap_big(mon_)], ["ICE_BEAM", "PLAY_ROUGH"])
        mon_.energy = mon_.charged[cheap_big(mon_)[0]].energy
        self.assertEqual(allowed_throws(mon_), [True, True, mon_.energy >= mon_.charged[cheap_big(mon_)[1]].energy])

    def test_fitting_recovers_the_signal_and_respects_masks(self):
        from mango_pomdp.opponent_model import _sigmoid, _softmax, fit_logistic, fit_softmax
        rng = random.Random(0)
        X = [[1.0, rng.random()] for _ in range(300)]
        y = [int(rng.random() < _sigmoid(-2 + 4 * x[1])) for x in X]
        w = fit_logistic(X, y, l2=0.1)
        self.assertGreater(w[1], 2)
        self.assertLess(w[0], -0.5)
        # Three choices; the last is only sometimes available, and taken when x is high.
        masks = [[True, True, x[1] > 0.5] for x in X]
        labels = [2 if m[2] and x[1] > 0.7 else int(x[1] > 0.3) for x, m in zip(X, masks)]
        W = fit_softmax(X, labels, masks, l2=0.1)
        self.assertEqual(W[0], [0.0, 0.0])
        p = _softmax([sum(a * b for a, b in zip(row, [1.0, 0.9])) for row in W], [True, True, True])
        self.assertEqual(max(range(3), key=lambda k: p[k]), 2)
        self.assertEqual(_softmax([0.0, 0.0, 9.0], [True, True, False])[2], 0.0)

    def test_learned_opponent_throws_and_shields_as_its_model_says(self):
        import tempfile
        from pathlib import Path
        from mango_pomdp.opponent_model import Learned, OpponentModel
        b = self.battle()
        b.sides[1].mon.energy = 100
        ice_punch = b.sides[0].mon.charged[0]
        bait = Learned(self.model(shield=-30, cheap=30), b, 1, seed=0)
        self.assertEqual(bait.act(b.view(1)), CHARGED(0))       # Ice Beam, the cheaper one
        self.assertFalse(bait.shield(b.view(1), ice_punch))
        nuke = Learned(self.model(shield=30, big=30), b, 1, seed=0)
        self.assertEqual(nuke.act(b.view(1)), CHARGED(1))
        self.assertTrue(nuke.shield(b.view(1), ice_punch))
        b.sides[1].shields = 0
        self.assertFalse(nuke.shield(b.view(1), ice_punch))     # nothing to shield with
        b.sides[1].mon.energy = 0
        self.assertEqual(Learned(self.model(cheap=30), b, 1, seed=0).act(b.view(1)), FAST)   # can't afford one
        path = Path(tempfile.mkdtemp()) / "model.json"
        m = self.model(shield=1.5, cheap=-0.5)
        m.save(path)
        back = OpponentModel.load(path)
        self.assertEqual((back.shield, back.throw), (m.shield, m.throw))

    def test_learned_opponent_switches_and_picks_as_its_model_says(self):
        from mango_pomdp.opponent_model import PICK, SWITCH_F, Learned, features_pick, features_switch
        b = Battle([[mon("medicham"), mon("azumarill"), mon("swampert")],
                    [mon("azumarill"), mon("registeel"), mon("skarmory")]], seed=0)
        self.assertEqual(len(features_switch(b, 1)), len(SWITCH_F))
        self.assertEqual(len(features_pick(b, 1, 2)), len(PICK))
        m = self.model()
        m.switch = [30.0] + [0.0] * (len(SWITCH_F) - 1)
        m.pick = [0.0, -30.0, 0.0]   # brings in the one with the least HP
        b.sides[1].mons[1].hp = 50
        always = Learned(m, b, 1, seed=0)
        self.assertEqual(always.act(b.view(1)), SWITCH(1))
        m.switch[0] = -30.0
        self.assertNotEqual(Learned(m, b, 1, seed=0).act(b.view(1))[0], "switch")
        b.sides[1].mons[0].hp = 0
        self.assertEqual(Learned(m, b, 1, seed=0).replace(b.view(1)), 1)
        self.assertEqual(m.p_pick(b, 1, [1, 2])[0] > 0.99, True)

    def test_belief_picks_out_an_opponent_that_plays_like_the_model(self):
        from mango_pomdp import opponent_model
        from mango_pomdp.opponent_model import Learned
        from mango_pomdp.policies import STYLES
        saved = opponent_model._cached.get("model", "unset")
        model = self.model(shield=30, cheap=-30, big=-30)   # shields everything, never throws
        opponent_model._cached["model"] = model
        try:
            rng = random.Random(3)
            hits = 0
            for g in range(4):
                teams = [prior.sample_team(rng), prior.sample_team(rng)]
                battle = Battle([build_team(gd, teams[0]), build_team(gd, teams[1])], seed=g)
                belief = Belief(gd, prior, me=0, n=200, styles=STYLES + ("learned",), seed=g)
                belief.observe(battle.log)
                battle.play([Heuristic("baiter", seed=g), Learned(model, battle, 1, seed=g)], [belief])
                post = belief.style_posterior()
                hits += max(post, key=post.get) == "learned"
            self.assertGreaterEqual(hits, 3)
        finally:
            if saved == "unset":
                opponent_model._cached.pop("model", None)
            else:
                opponent_model._cached["model"] = saved

    def test_planner_rolls_out_against_the_learned_opponent(self):
        from mango_pomdp import opponent_model
        saved = opponent_model._cached.get("model", "unset")
        opponent_model._cached["model"] = self.model(shield=1.0, cheap=0.5, big=-0.5)
        try:
            me = make_player("planner-learned", gd, prior, 0, rollouts=4)
            b = play(gd, [prior.sample_team(random.Random(1)), prior.sample_team(random.Random(2))],
                     [me, Heuristic("baiter", seed=3)], seed=4)
            self.assertTrue(b.done)
        finally:
            if saved == "unset":
                opponent_model._cached.pop("model", None)
            else:
                opponent_model._cached["model"] = saved


def payoff(battle, duel):
    a, b = duel.f
    margin = battle.sides[0].mon.hp / a.species.hp - battle.sides[1].mon.hp / b.species.hp
    return (1 - duel.w) * {0: 1, -1: 0, 1: -1}[battle.winner] + duel.w * margin


class DuelTests(unittest.TestCase):
    def test_matrix_games(self):
        x, y, v = solve_matrix([[1, -1], [-1, 1]])   # matching pennies
        self.assertAlmostEqual(v, 0)
        self.assertAlmostEqual(x[0], 0.5)
        x, y, v = solve_matrix([[0, -1, 1], [1, 0, -1], [-1, 1, 0]])   # rock paper scissors
        self.assertAlmostEqual(v, 0)
        for p in x + y:
            self.assertAlmostEqual(p, 1 / 3)
        x, y, v = solve_matrix([[3, 1], [4, 2]])     # saddle point
        self.assertEqual((x, y, v), ([0.0, 1.0], [0.0, 1.0], 2))

    def test_solver_predicts_the_simulator(self):
        for a, b, shields in (("registeel", "swampert", (1, 1)), ("medicham", "azumarill", (0, 0))):
            duel = Duel(Fighter.of(gd, a), Fighter.of(gd, b))
            v = duel.value(duel.start(shields))
            self.assertAlmostEqual(payoff(play_out(duel, shields, seed=1), duel), v, places=9)

    @unittest.skipUnless(_library(), "no C compiler")
    def test_c_solver_matches_python_exactly(self):
        # Includes a mirror match (CMP ties are coin flips) and moves with buff chances.
        cases = (("medicham", "azumarill", (1, 0)), ("medicham", "medicham", (0, 0)),
                 ("melmetal", "altaria", (0, 1)), ("registeel", "swampert", (1, 1)))
        for a, b, shields in cases:
            fa, fb = Fighter.of(gd, a), Fighter.of(gd, b)
            py, c = Duel(fa, fb), CDuel(fa, fb)
            s = py.start(shields)
            self.assertEqual(py.value(s), c.value(s), (a, b))
            sp, sc = py.strategy(s, 0), c.strategy(s, 0)
            self.assertEqual((sp.payoffs, sp.mix), (sc.payoffs, sc.mix), (a, b))

    def test_solver_cmp_goes_by_attack_before_the_shadow_bonus_and_buffs(self):
        # Both at 1 HP with full energy and no shields: whoever throws first wins.
        for solver in [Duel] + ([CDuel] if _library() else []):
            mirror = solver(Fighter.of(gd, "swampert_shadow"), Fighter.of(gd, "swampert"))
            s = list(mirror.start((0, 0), (100, 100)))
            s[HP] = s[HP + 1] = 1
            s[ATK + 1] = 4   # the regular one buffed: still a tie, so a coin flip
            self.assertAlmostEqual(mirror.strategy(tuple(s), 0).payoffs[1][1], 0, delta=0.05, msg=solver.__name__)
            duel = solver(Fighter.of(gd, "registeel"), Fighter.of(gd, "swampert"))
            s = list(duel.start((0, 0), (100, 100)))
            s[HP] = s[HP + 1] = 1
            s[ATK] = 4       # Registeel buffed still throws second
            self.assertLess(duel.strategy(tuple(s), 0).payoffs[1][1], -0.5, solver.__name__)

    def test_solution_cannot_be_exploited(self):
        duel = Duel(Fighter.of(gd, "registeel"), Fighter.of(gd, "swampert"))
        v = duel.value(duel.start((1, 1)))
        for seed in range(3):
            for foe in ("shielder", "baiter", "nuker", "casual", "random"):
                opponent = make_player(foe, gd, prior, seed)
                as0 = payoff(play_out(duel, (1, 1), [DuelPlayer(duel, seed), opponent], seed), duel)
                as1 = payoff(play_out(duel, (1, 1), [make_player(foe, gd, prior, seed), DuelPlayer(duel, seed)], seed), duel)
                self.assertGreaterEqual(as0, v - 1e-9, foe)
                self.assertLessEqual(as1, v + 1e-9, foe)


class RealTimeTests(unittest.TestCase):
    """The real-time bot (realtime.RealTime): it thinks while the arena waits and answers from that."""

    def step(self, b, bot, foe):
        bot.before_turn(b.view(0))
        start = len(b.log)
        b.step([bot, foe])
        bot.observe(b.log[start:])

    def test_its_name_and_settings(self):
        from mango_pomdp.match import valid_player
        from mango_pomdp.realtime import RealTime
        bot = make_player("pomcp-rt:react=50", gd, prior, 1, rollouts=4, teams=[])
        self.assertIsInstance(bot, RealTime)
        self.assertEqual((bot.react, bot.z_switch, bot.all_decisions), (0.05, 2.0, True))
        self.assertTrue(valid_player("pomcp-rt"))
        with self.assertRaises(ValueError):
            make_player("pomcp-list-both-all:react=50", gd, prior, 1, rollouts=4, teams=[])

    def test_an_action_it_thought_about_in_the_wait_is_answered_from_it(self):
        b = Battle([[mon("medicham"), mon("registeel"), mon("swampert")],
                    [mon("azumarill"), mon("skarmory"), mon("altaria")]], seed=0)
        bot = make_player("pomcp-rt", gd, prior, 1, rollouts=6, teams=[])
        bot.start(0)
        bot.observe(b.log)
        bot.before_turn(b.view(0))
        self.assertFalse(bot.ponder(b.view(0), 60.0))   # six rounds, well within a minute
        b.step([bot, Scripted()])
        kind, ready, done, _ = bot.asked[0]
        self.assertEqual(kind, "act")
        self.assertEqual((ready, done), (6, 6))   # nothing more to search once asked

    def test_it_thinks_ahead_through_its_own_fast_move(self):
        # Turtonator's Incinerate takes five turns. While it runs, the bot works on its next action, on
        # the battle as it will be if Registeel keeps fast moving, and is ready with it when asked.
        b = Battle([[mon("turtonator"), mon("medicham"), mon("swampert")],
                    [mon("registeel"), mon("azumarill"), mon("skarmory")]], seed=0)
        bot = make_player("pomcp-rt:react=60000", gd, prior, 1, rollouts=4, teams=[])   # asked: no time limit
        foe = Scripted()
        bot.start(0)
        bot.observe(b.log)
        for _ in range(30):
            if b.sides[0].busy_until > b.turn + 1 and b.view(0).foe_seen()["registeel"]["fast"]:
                break
            self.step(b, bot, foe)
        else:
            self.fail("the bot never started a fast move with turns to go")
        belief = bot.belief
        before = (dict(belief.counter.energy), list(belief.weights), [p.moves for p in belief.particles])
        bot.before_turn(b.view(0))
        self.assertFalse(bot.ponder(b.view(0), 60.0))
        self.assertIsNotNone(bot._plan[1][0].belief)   # a foreseen action, on a copy of the belief
        self.assertIs(bot.belief, belief)
        self.assertEqual(before, (dict(belief.counter.energy), list(belief.weights), [p.moves for p in belief.particles]))
        while b.sides[0].busy_until > b.turn:
            self.step(b, bot, foe)
        asked = len(bot.asked)
        self.step(b, bot, foe)
        kind, ready, _, _ = bot.asked[asked]
        self.assertEqual(kind, "act")
        self.assertEqual(ready, 4)

    def test_without_the_wait_an_action_takes_about_react(self):
        # 10,000 rounds would take tens of seconds; asked with nothing thought out, it stops near 50 ms.
        b = Battle([[mon("medicham"), mon("registeel"), mon("swampert")],
                    [mon("azumarill"), mon("skarmory"), mon("altaria")]], seed=0)
        bot = make_player("pomcp-rt:react=50", gd, prior, 1, rollouts=10_000, teams=[])
        bot.start(0)
        bot.observe(b.log)
        bot.act(b.view(0))
        kind, ready, done, took = bot.asked[0]
        self.assertEqual((kind, ready), ("act", 0))
        self.assertLess(done, 10_000)
        self.assertLess(took, 1.0)   # room for a busy computer

    def test_shields_and_picks_get_all_their_rounds(self):
        # The battle stops for a shield or a pick, so neither is cut short, whatever the time limit.
        b = Battle([[mon("medicham"), mon("registeel")], [mon("swampert"), mon("azumarill")]], seed=0)
        bot = make_player("pomcp-rt:ms=1", gd, prior, 1, rollouts=6, teams=[])
        bot.start(0)
        bot.observe(b.log)
        bot.shield(b.view(0), b.sides[1].mon.charged[0])
        self.assertEqual(bot.asked[0][:3], ("shield", 0, 6))

    def test_paced_like_the_arena_it_foresees_most_actions(self):
        from experiments.real_time import Clocked, play_paced
        gamedata.use("mega_great_league")
        try:
            pool = mega.team_pool("pvpoke")
            teams = [list(mega.teams[pool[0]].spec), list(mega.teams[pool[1]].spec)]
            bot = make_player("pomcp-rt", mega, TeamPrior(mega), 1, rollouts=2, teams=[mega.teams[k] for k in pool[1:]])
            b = play_paced(mega, teams, [Clocked(bot), Clocked(Heuristic("baiter", seed=2))], seed=3)
        finally:
            gamedata.use("great_league")
        self.assertTrue(b.done)
        acts = [x for x in bot.asked if x[0] == "act" and x[1] is not None]
        self.assertTrue(acts)
        self.assertGreater(sum(x[1] > 0 for x in acts), len(acts) / 2)


class UnknownHPTests(unittest.TestCase):
    """The opponent's HP as a bar and their stats unknown (screen.py, Planner._blur, experiments.unknown_hp)."""

    def battle(self):
        import dataclasses
        b = Battle([[mon("medicham"), mon("registeel")], [mon("azumarill"), mon("skarmory")]], seed=0)
        for m in b.sides[1].mons:   # stats of their own: bulkier than the data says
            m.species = dataclasses.replace(m.species, def_=m.species.def_ * 1.04, hp=round(m.species.hp * 1.05))
            m.hp = m.species.hp
        return b

    def test_the_bar(self):
        from mango_pomdp.screen import shown_hp
        self.assertEqual(shown_hp(0, 150, 140, 50), 0)
        self.assertEqual(shown_hp(150, 150, 140, 50), 140)   # a full bar is full HP, in the data's units
        self.assertEqual(shown_hp(1, 150, 140, 50), 1)       # a sliver still shows
        for hp in range(1, 150):
            shown = shown_hp(hp, 150, 140, 50)
            self.assertLessEqual(abs(shown / 140 - hp / 150), 1 / 50)   # within a step of the truth

    def test_a_bar_view_hides_their_exact_hp_and_stats(self):
        from mango_pomdp.screen import BarView, shown_hp
        b = self.battle()
        foe = b.sides[1].mon
        foe.hp -= 37
        v = BarView(b, 0, gd, 50)
        self.assertIs(v.foe_species, gd.species["azumarill"])
        self.assertEqual(v.foe_hp, shown_hp(foe.hp, foe.max_hp, gd.species["azumarill"].hp, 50))
        self.assertNotEqual(v.foe_hp, foe.hp)
        self.assertEqual(b.view(0).foe_hp, foe.hp)   # a plain view still has it exactly
        self.assertEqual(v.foe_hp_of("skarmory"), gd.species["skarmory"].hp)   # full: shown as full

    def test_its_events_carry_the_bar_not_their_hp(self):
        from mango_pomdp.screen import screen_events, shown_hp
        b = self.battle()
        for _ in range(8):
            b.step([Scripted(), Scripted()])
        hits = [e for e in b.log if e.kind == "fast" and e.side == 0]
        self.assertTrue(hits)
        data_hp, true_max = gd.species["azumarill"].hp, b.sides[1].mons[0].max_hp
        for e, s in zip(hits, screen_events(hits, 0, b, gd, 50)):
            before = shown_hp(e.info["target_hp"], true_max, data_hp, 50)
            after = shown_hp(e.info["target_hp"] - e.info["damage"], true_max, data_hp, 50)
            self.assertEqual((s.info["target_hp"], s.info["damage"]), (before, before - after))
        theirs = [e for e in b.log if e.kind == "fast" and e.side == 1]
        self.assertEqual([e.info for e in screen_events(theirs, 0, b, gd, 50)], [e.info for e in theirs])

    def test_each_round_draws_their_hp_from_the_step_and_their_stats_within_the_spread(self):
        bot = make_player("pomcp-list-both-all:z_switch=2,bar=50,spread=0.05", gd, prior, 1, rollouts=2, teams=[])
        self.assertEqual((bot.hp_bar, bot.spread), (50, 0.05))
        b = Battle([[mon("medicham")], [mon("azumarill")]], seed=0)
        bot.start(0)
        sp = gd.species["azumarill"]
        half = sp.hp / 100
        hps, atks = set(), set()
        for _ in range(40):
            c = b.clone()
            c.sides[1].mon.hp = 80
            bot._blur(c)
            m = c.sides[1].mon
            self.assertLessEqual(abs(m.hp - 80), half + 0.5)
            self.assertLessEqual(abs(m.species.atk / sp.atk - 1), 0.05 + 1e-9)
            self.assertLessEqual(abs(m.species.def_ / sp.def_ - 1), 0.05 + 1e-9)
            hps.add(m.hp)
            atks.add(m.species.atk)
        self.assertGreater(len(hps), 1)
        self.assertGreater(len(atks), 1)
        c = b.clone()
        c.sides[1].mon.hp = 80
        bot._blur(c, worst=True)   # for a decision that must be sure: the top of the step, the strongest draw
        self.assertEqual(c.sides[1].mon.hp, int(80 + half))
        self.assertAlmostEqual(c.sides[1].mon.species.def_, sp.def_ * 1.05)

    def test_without_the_settings_nothing_is_drawn(self):
        bot = make_player("pomcp-list-both-all:z_switch=2", gd, prior, 1, rollouts=2, teams=[])
        self.assertEqual((bot.hp_bar, bot.spread), (None, 0.0))

    def test_a_battle_against_stats_of_their_own(self):
        from experiments.unknown_hp import make_bot, play_unknown
        from mango_pomdp.screen import HPBar
        gamedata.use("mega_great_league")
        try:
            pool = mega.team_pool("pvpoke")
            teams = [mega.teams[pool[0]].spec, mega.teams[pool[1]].spec]
            mp = TeamPrior(mega)
            results = []
            for variant in ("exact", "bar", "blur"):
                bot = make_bot(variant, mega, mp, 1, 2, [mega.teams[k] for k in pool[1:]], 50, 0.05)
                self.assertEqual(isinstance(bot, HPBar), variant != "exact")
                b = play_unknown(mega, teams, bot, Heuristic("baiter", seed=2), seed=3)
                self.assertTrue(b.done)
                self.assertNotEqual([m.max_hp for m in b.sides[1].mons],
                                    [mega.species[m.species.id].hp for m in b.sides[1].mons])
                results.append(b.reward(0))
        finally:
            gamedata.use("great_league")


if __name__ == "__main__":
    unittest.main()
