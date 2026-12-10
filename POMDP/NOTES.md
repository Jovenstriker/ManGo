# ManGo POMDP: lab notes

Every experiment and result, in the order they were done. For what the bot is and how to run it, see [README.md](README.md).

An exploration of the AA228/CS238 project proposal *ManGo: Gotta Predict 'Em All*: treat a
Pokémon GO trainer battle as a POMDP and plan against an opponent whose team, moves, energy
and play style are hidden.

It's separate from the [ManGo app](https://github.com/Jovenstriker/ManGo), where this folder
also lives, as `POMDP/`. Nothing here is imported by the app's `App/`, `PvPCore/` or `Extension/`,
and nothing there is changed. It's Python 3.10+ (standard library only; `python3` on a Mac can
be the system 3.9) with one C file for speed, compiled automatically when a C compiler is around.
It has its own copy of PvPoke's data in `data/`. The link to ManGo is conceptual: ManGo's screen
reader produces the observations a player gets, and its `OpponentTracker` does the energy
counting that `belief.EnergyCounter` does here.

Your recorded battles (the Battle Turns export) never go to GitHub. The experiments that replay them
look for a `Battle Turns` folder next to this one.

MIT license (`LICENSE`). The data in `data/` comes from [PvPoke](https://github.com/pvpoke/pvpoke),
under its MIT license (`data/PVPOKE_LICENSE`).

    git clone https://github.com/Jovenstriker/mango-pomdp && cd mango-pomdp   # or POMDP/ in ManGo
    python3 -m experiments.demo --seed 3 --opponent nuker      # a 3v3 battle, narrated
    python3 -m experiments.tournament --games 150              # 3v3 win rates
    python3 -m experiments.top_teams select                    # pick a top Mega Great League team
    python3 -m experiments.top_teams evaluate 25 --lead 2 --plan   # and a game plan against the rest
    python3 -m experiments.play --hints                        # play a 3v3 against the planner
    python3 -m unittest discover tests

The subject is full 3v3 battles, where the opponent's team, moves, energy and play style are hidden.

## Battle rules

`battle.py` follows PvPoke's
[guide to fast move registration](https://pvpoke.com/articles/strategy/guide-to-fast-move-registration/):

- A fast move's damage and energy register on its last turn, duration − 1 turns after it's
  used. A 1-turn move registers on the turn it's used.
- A charged move goes first, before any fast move landing that turn. It interrupts every fast
  move in progress, including one the opponent starts that same turn (a "sneak"): each lands
  right after the charged move, unless the charged move knocked its user out, which cancels it.
  This is how PvPoke's `Battle.js` does it ("floating" fast moves). Until 2026-11-30 the
  simulator landed them first, so a fast move could knock out a Pokémon before its throw went
  off. Then both cooldowns reset, so both Pokémon act again on the next turn. Interrupting a long
  fast move early grants its user "free" turns; throwing on the turn it registers grants none.
- Charged moves thrown on the same turn go in CMP order: the higher Attack stat first, as the
  Pokémon is, without a shadow's attack bonus or any buffs (equal is a coin flip). A Pokémon
  knocked out by the first one doesn't throw its own.

Some of the earlier results below were computed before the 2026-11-30 fix to the order of fast and
charged moves, and haven't been rerun. The fix only changes a battle when a throw meets a fast move that would
knock out its user, or a throw knocks out a Pokémon whose fast move was still going. The same goes
for the change to the switch timer (every charged move takes 10 s off both) and to the baiter
(credible baits only). Arena battles saved under earlier rules are left out of `opponent_model --arena`.

**The game data.** Everything before 2026-12-10 uses PvPoke's game data of early November (2026-11-01 for
Great League, 2026-11-03 for Mega Great League, plus a few Pokémon and moves from 2026-11-12). Those files
are kept as `data/great_league_2026_11.json` and `data/mega_great_league_2026_11.json`, and
`gamedata.use("mega_great_league_2026_11")` loads one, so earlier results can be rerun as they were. From
2026-12-10 the data is PvPoke's of 2026-12-09, with its 2026-12-06 rebalance of 8 moves: Brutal Swing
(power 55 → 60), Cross Chop (55 → 60), Dig (energy 50 → 45), Heat Wave (power 75 → 85), Mud Bomb
(power 65 → 75, energy 45 → 50), Rock Slide (power 75 → 70, energy 45 → 40), Rock Throw (energy gain 5 → 4)
and Triple Axel (energy 45 → 40). No Pokémon's stats changed. Three of the moves are on PvPoke's 48 top
teams (Brutal Swing, Mud Bomb, Rock Slide), and 15 of the other 67 teams, known only by species, now get
a different recommended moveset. Every Pokémon the old files had is kept, with the new numbers, even the 22
that left the top 200 in each format. The arena's rules version went to 7, which starts its records over.
`openings_25.json`, the opening book for team #25, was computed with the old numbers.

On the new data the bot plays as well as before. `pomcp-list-both-all:z_switch=2` against `planner-list`,
both at 96 rollouts, on the same 100 team pairs of all 115 teams (`head_to_head --format`), won 0.770 ±
0.026 with the new data and 0.748 ± 0.027 with the old: +0.022 ± 0.033 pair by pair, within noise (35 pairs
came out differently). Against Solaceonx's live Engine it is also unchanged (below).

## 3v3 battles as a POMDP

| POMDP piece | Here |
|---|---|
| State | Both teams' HP, energy and buff stages, shields, switch timers, who is mid fast move, the battle clock, plus the opponent's hidden team, movesets and play style |
| Actions | When your fast move finishes: fast move, a charged move you can afford, or a switch. When a charged move comes in: shield or not. After a faint: which Pokémon to bring in |
| Transitions | `battle.py`: deterministic 0.5s turns following PvPoke's `Battle.js` and its fast move registration guide (damage formula, fast moves register on their last turn, charged moves interrupt fast moves and reset cooldowns, CMP, 45s switch timer, of which every charged move takes 10 s off both players', shielded or not, 4-minute clock). Randomness comes only from buff chances, CMP ties, and the opponent's policy |
| Observations | `battle.View`: your team in full; the opponent's active Pokémon, its HP and buff stages, shields, Pokémon left, and every move they've used. Never their energy, bench or unused moves |
| Reward | +1 win, −1 loss, 0 tie, at the end |

## Sources of uncertainty, and how each is handled

**Energy** is hidden but deterministically inferable. You see every fast move and know its
energy and length, so `EnergyCounter` counts it exactly; ManGo does the same from the screen.
Their switch timer is counted the same way. The tests check that the count always equals the
true energy.

**Team and movesets** come from a structured prior (`team_prior.py`). Species are weighted
by PvPoke rank. Teams are reweighted against shared weaknesses and against counters all
three members share, so "three Pokémon that all lose to one meta threat" is unlikely, as in the
proposal. Shared counters are weighted by rarity, because Mimikyu and Cramorant beat almost
everything and so carry no signal. Movesets follow PvPoke's usage counts.

**Play style** is a distribution over four opponent models (`policies.py`): *shielder*,
*baiter*, *nuker* and *casual*. Each one is stochastic (ε = 0.1), so it defines a likelihood
for every decision you see the opponent make. The baiter baits only when the bait is credible:
while you have a shield, it throws its cheaper move if its bigger one is affordable too (counting
energy, you can't tell which is coming), or the cheaper one is a threat on its own (it would knock
you out, or do 40% of your HP). Otherwise it keeps fast moving toward the bigger one. Until
2026-11-30 it baited whenever it could, even with a cheap move that barely scratched you.
Every style's "bigger" or "hardest" move counts damage only up to a knockout, and between two
equal hits it's the cheaper: Altaria's Sky Attack (50 energy, Flying from a Flying type) does what
Flamethrower (55) does to Hippowdon, and until 2026-12-02 the baiter threw Flamethrower there,
the first one listed. The searches leave such a move out of their options altogether
(`policies.undominated`): a charged move that another does as well for no more energy, with a
stat change at least as good. A chance that only helps (Moonblast's 10% drop to their Attack)
counts for a move, so Moonblast (50 energy, 52 to Hippowdon) beats Flamethrower too; a move with a
stat change is beaten only by one with the same change, and one that lowers its own stats beats
nothing. A Pokémon with a form ability keeps all its moves (Cramorant's Dive catches a Gulp Missile).
Planner against planner, the rule makes no measurable difference: with credible baits as its own
policy it scores 0.505 ± 0.029 against the old rule, over 150 pairs of listed Mega Great League
teams from both sides. That's expected, since in the simulator the defending controller is told
which move is coming, so no bot falls for a bait. It's against people counting energy, who
don't know the move, that a bait that can't be the big move just wastes energy.

`belief.py` combines these into a particle filter (200 particles). Each particle is one full
hypothesis: three species, their movesets, and a style.

- When a reveal contradicts a particle, that particle is repaired from the conditional prior.
- Each decision you see the opponent make reweights the particles by how likely it was under
  each particle's style: fast moving when they could have thrown, which move they threw, and
  whether they shielded.

## The 3v3 planner

`planner.py` is online lookahead with rollouts (Kochenderfer et al., *Algorithms for Decision
Making*, ch. 22). At each decision that matters:

1. Sample K = 12 hypotheses from the belief and turn each into a full battle state.
2. For every candidate action, play it, then roll out to the end of the battle. You play the
   *baiter* heuristic; the opponent plays the sampled style.
3. Score every action on the same hypotheses and random seeds (common random numbers).

The planner keeps the rollout policy's own choice unless a paired test says another action is
better by more than one standard error. Without that test, in an earlier run, the planner lost
to its own rollout policy (0.52 vs baiter's 0.58). With it, the planner beats baiter clearly.

**The actions.** On every turn your Pokémon is free, you can:
- fast move, which locks it in for that move's length;
- throw a charged move you have the energy for;
- switch to either bench Pokémon, when the 45-second switch timer allows;
- wait: do nothing, and stay free next turn.

When they throw, you shield or don't, while you have shields. After a faint, you pick who comes
in. A switch on the turn the opponent throws takes the throw on the incoming Pokémon
("catching" it). Both sides choose blind, so catching means predicting the throw turn from
counted energy. Waiting keeps a Pokémon with a multi-turn fast move free for that turn.

By default (`any`) the planner weighs every legal action on every free turn. Its `switch_at`
option can narrow that to save rollouts; append `@start`, `@zero-turn`, `@catch` or `@any` to a
planner's name:

| `switch_at` | Besides fast and charged moves, the planner weighs |
|---|---|
| `start` | switches within 2 turns of a new matchup |
| `zero-turn` | that, and switches in the pause after any charged move (thrown, shielded or taken): a 0-turn switch, which costs no turn |
| `catch` | that, and whenever their counted energy is within one fast move of a charged move: switching now, or waiting and switching the turn they throw |
| `any` (default) | every legal action on every free turn: all of the above, plus switching or waiting on any other turn |

With `any`, a wait or switch at a moment the mechanics don't favor has to beat the default by
3 standard errors instead of 1. With a dozen noisy rollouts on every turn, a plain one-standard-
error test let the planner wander off its default by chance. It then played worse (0.805,
below).

**Farming down.** The planner weighs one more line on every free turn: fast moves only, no
charged moves and no switches, until the opponent's Pokémon in now faints (`planner._Farm`).
That banks the energy for the next matchup. A plain fast move can't show what this is worth,
because its rollouts then go back to the default policy, which throws whenever it can. The
planner with this line beats the same planner without it 0.552 ± 0.021. That's
`planner-list-mixed`, over 250 random pairs of listed Mega Great League teams, played from both
sides.

**Good timing.** The planner's default, which is also its rollout policy, is the baiter
heuristic with two additions:
- *Throw timing* (`policies.Timed`). The opponent's fast move in progress still lands, right
  after a charged move, and cooldowns reset, which hands them the turns they had left. So it
  holds a throw until their fast move lands, fast moving meanwhile if its own move ends in
  time, and waiting otherwise.
- *Catching.* When a big hit is coming that a bench Pokémon takes much less of, it stays free
  and switches on the throw turn.

These are heuristics, and sometimes throwing at once is better. Each free turn the planner
weighs throwing now against them. On 100 paired Great League games against the heuristic
styles:

| Planner | Win rate | Seconds per battle |
|---|---|---|
| `catch`, no good timing (the previous default) | 0.828 ± 0.025 | 2.7 |
| `catch` with good timing | 0.845 ± 0.025 | 2.8–3.4 |
| `any`, plain one-standard-error test | 0.805 ± 0.027 | 3.8 |
| `any`, waits and switches off key moments need 2 standard errors | 0.843 ± 0.024 | 4.0 |
| **`any`, 3 standard errors (default)** | **0.858 ± 0.024** | 4.7 |

The two tables above, and the switching comparisons just below, come from earlier versions:
before free 0-turn switches, and (below) before good timing and `any`, when `catch` was the
default. The 3v3 tournament, team #25's results and your battles further down were rerun with
the current rules and planner. With `catch`, measured on paired games:

| Switching | Great League tournament | #25 vs heuristic styles | #25 vs the planner (`@start`) | Catches per game |
|---|---|---|---|---|
| `start` | 0.798 ± 0.023 | 0.961 | 0.721 | 0.00–0.01 |
| `zero-turn` | 0.807 ± 0.023 | | | |
| `catch`, plain rollouts | | 0.963 | 0.697 | 0.05–0.06 |
| `catch`, catching rollouts | 0.803 ± 0.023 | 0.960 | 0.676 | 0.07–0.09 |

Head to head, the same planner (`planner-list`) on 250 random pairs of the listed Mega Great
League teams, each played from both sides so team strength cancels:

| Matchup | Win rate |
|---|---|
| `catch` vs `start` | 0.512 ± 0.021 |
| `zero-turn` vs `start` | 0.532 ± 0.018 |

The planner does use these options. With `catch` it waits about 0.1–0.2 times a game, and about
half of its catches land on a Pokémon that resists the move. They don't change the win rate,
though. The switch timer allows only about one switch a game, and without these options the
planner spends it at the start of a matchup anyway. Team #25's dip against the planner
(rightmost column, 376 games each, about ±0.023) doesn't show up head to head. The bug fix that
came with catching mattered more: rollouts now know when the opponent is mid fast move. That
fix alone took the planner from 0.753 to 0.798 on the tournament's games.

Ablations, by player name:

| Player | What it is |
|---|---|
| `random`, `shielder`, `baiter`, `nuker`, `casual` | Baselines: the heuristics on their own |
| `planner` | The full belief: structured prior plus four styles |
| `planner-1style` | Structured prior, but assumes every opponent is a baiter |
| `planner-flat` | Flat prior (uniform over the top 100 species, uniform moves) and one style |
| `oracle` | Same planner, but knows the opponent's real team and style. An upper bound, and not legal |

## 3v3 results

`python3 -m experiments.tournament --games 150 --players random shielder baiter nuker casual planner-flat planner-1style planner planner-mixed oracle`:
each player plays 300 battles. Each game is 2 battles with the teams swapped, and the opponent
style is drawn uniformly. Ties count as half a win. The run took about 18 minutes on 10 cores.
These numbers use the final rules and planner: charged moves reset cooldowns, both sides choose
simultaneously, 0-turn switches are free, and the planner weighs every legal action on every
free turn, with good timing as its default and the farm-down line.

| Player | Win rate | vs shielder | vs baiter | vs nuker | vs casual |
|---|---|---|---|---|---|
| random | 0.353 ± 0.028 | 0.309 | 0.284 | 0.421 | 0.390 |
| shielder | 0.545 ± 0.029 | 0.471 | 0.439 | 0.632 | 0.622 |
| baiter | 0.565 ± 0.029 | 0.603 | 0.453 | 0.605 | 0.598 |
| nuker | 0.452 ± 0.029 | 0.382 | 0.345 | 0.441 | 0.616 |
| casual | 0.400 ± 0.028 | 0.368 | 0.297 | 0.388 | 0.530 |
| planner-flat | 0.820 ± 0.022 | 0.794 | 0.770 | 0.803 | 0.902 |
| planner-1style | 0.780 ± 0.024 | 0.765 | 0.743 | 0.750 | 0.854 |
| **planner** | **0.830 ± 0.022** | 0.853 | 0.757 | 0.829 | 0.878 |
| planner-mixed | 0.827 ± 0.022 | 0.824 | 0.797 | 0.816 | 0.866 |
| oracle | 0.910 ± 0.017 | 0.926 | 0.811 | 0.961 | 0.939 |

**What these win rates are, and aren't.** The opponents are the four heuristic styles, and
the planner's opponent model is those same four styles, so its belief soon finds which one it
faces and its rollouts predict it closely. The styles are weak: fixed rules for throws and
shields, switching only at a new matchup, no waiting and no throw timing. So 0.83 means much
stronger than simple rule-based play, not that it would beat people 83% of the time. Against an
equally strong planner it's 0.5 by symmetry, and the Mega Great League experiments below play it
against itself. It hasn't been played against people. Automated live play is against Niantic's
terms, so the real-world checks are your recorded battles and decision regret.

What this says:

- **Lookahead is most of the win.** Every planner beats every heuristic by over 20 points,
  including baiter, which is the planner's own rollout policy.
- **Farming down helps everyone.** Adding the farm-down line raised every planner by 1–3
  points, the planner from 0.800 to 0.830. The planner's worst style, baiter, went from 0.703
  to 0.757.
- **A prior over all Great League teams isn't paying for itself yet.** The full belief, the
  single-style belief and the flat prior are within about two standard errors of each other
  (0.78–0.83). When the opponent's team is known to come from a short list, the belief does
  pay: see the Mega Great League experiment below.
- **The learned opponent doesn't cost anything here.** `planner-mixed` adds the opponent
  model learned from your recordings (below) as a fifth type, and plays these opponents as well
  as `planner` does (0.827), with the best result against baiter.
- **There's real value in information left to capture.** The oracle wins 8 points more.
  Telling apart what it gains from knowing the team and moves versus knowing the style is the
  obvious next ablation.

## Picking a team from PvPoke's top Mega Great League teams

`data/mega_great_league_top_teams.csv` is PvPoke's export of its 48 top Mega Great League teams
(1500 CP, Mega Evolutions allowed). The task: pick one, and find a way to play it that beats
the other 47. `experiments/top_teams.py` does it, and `results/mega_team25.txt` has the full
outputs, including a game plan for every opponent.

**What it needed.**

- *Data.* `data/mega_great_league.json` comes from PvPoke's Mega Great League rankings, keeping
  every Pokémon and move on the listed teams. The export abbreviates moves ("DbI", "WBF").
  `trim_data.py` decodes them with PvPoke's own abbreviations: the game master's, else the
  initials of the move id. Each decodes to exactly one move in that species' movepool.
- *Form changes.* 14 of the 48 teams run Mimikyu and 11 run Cramorant, so the simulator now has
  Disguise, Gulp Missile and Hunger Switch (Morpeko), as PvPoke's Battle.js implements them.
- *A belief over the list.* With `TeamListPrior`, the opponent brings one of the other 47 teams,
  weighted by usage. Seeing their lead narrows it to the teams that fit. `planner-list` is the
  3v3 planner with that belief.
- *Simultaneous choices.* Both sides now choose from the start-of-turn state. Before, the second
  side saw the first side's switch on the same turn, and the planner's belief hadn't seen the
  new Pokémon yet. The tournament above always seated the planner first, so it never hit this.

**Picking the team** (`top_teams rank`, then `select`):

1. *Round robin with heuristic play* (all pairs, both sides the same style). Thievul / Cramorant
   / Stunfisk (#25) is strongest: it wins 0.66 and beats 34 of 47. PvPoke's team rating barely
   agrees with simulated strength; its top-rated team (#1) comes 31st.

Steps 2 and 3, which picked team #25 and its lead, ran on an earlier planner (`catch`, before
free 0-turn switches, good timing and farming down). They weren't rerun.

2. *The planner against the heuristic styles*, with each of the top 6 teams and each lead. This
   doesn't separate them: every team's best lead scores 0.955–0.979 and beats all 47.
3. *The tiebreak is a stronger opponent:* the same planner, which also knows the list. Each
   team with its best lead, 8 games per opponent:

| Team, lead | vs heuristic styles | vs the planner | Beaten (of 47) vs the planner |
|---|---|---|---|
| #25 Thievul / Cramorant / Stunfisk, Cramorant lead | 0.969 | 0.649 | 30 |
| #33 Melmetal / Corsola-G / Cramorant, Melmetal lead | 0.975 | 0.644 | 36 |
| #26 Cramorant / Marowak / Sableyeˢ, Cramorant lead | 0.971 | 0.577 | 25 |
| #33 again, Cramorant lead | 0.979 | 0.574 | 27 |
| #32 Cramorant / Marowak / Tinkaton, Cramorant lead | 0.959 | 0.564 | 25 |
| #36 Cramorant / Marowak / Mimikyu, Cramorant lead | 0.964 | 0.533 | 23 |
| #45 Cramorant / Mimikyu / Thievul, Cramorant lead | 0.955 | 0.505 | 18 |

The top two are close, so they were rerun at 16 games per opponent: #25 with a Cramorant lead
wins 0.638 ± 0.017 and beats 35. #33 with a Melmetal lead wins 0.630 ± 0.018 and also beats
35. #25 with a Thievul lead wins 0.624 ± 0.018 and beats 31. It's a near tie. #25 with a
Cramorant lead edges it on win rate, and it beats #33 head to head (#33 wins 0.06). With the
earlier planner (before waiting, catching and the rollout timing fix), #25 led by Thievul came
first, at 0.741 against that planner.

**Team #25, Cramorant / Thievul / Stunfisk, leading Cramorant**, with the final rules and
planner (farming down included). Against the heuristic styles, 4 games per opponent per style;
against the planner, 16 games per opponent. The opponent planner is `planner-list-mixed`, which
knows the list too:

| Our player | vs heuristic styles | Beaten | vs the planner | Beaten |
|---|---|---|---|---|
| baiter heuristic | 0.686 ± 0.017 | 34 | | |
| planner (format prior) | 0.916 ± 0.010 | 47 | | |
| planner-list | 0.959 ± 0.007 | 47 | 0.639 ± 0.017 | 32 |
| **planner-list-mixed** (styles + learned) | **0.975 ± 0.006** | **47** | **0.608 ± 0.018** | **31** |
| oracle (knows team and style) | 0.983 ± 0.005 | 47 | | |

Before farming down and the learned opponent, planner-list won 0.949 against the heuristics, and
0.625 (beating 31) against planner-list.

The opening book (`top_teams book 25 --lead 2`) was learned with an earlier planner. For each
lead the opponents can show, it played every opening against every listed team with that lead:
the planner's own opening, or a swap to either bench Pokémon on turn 0. It kept a swap only if
the swap won 0.1 more. It swaps to Stunfisk against Araquanid, Marowak, Ninetales and Sableyeˢ
leads, and to Thievul against Charjabug, Ursalunaˢ and Dusknoirˢ; against the rest the planner
chooses. Measured on games it wasn't built from, it added nothing (0.640 vs 0.638 for plain
planner-list then), so it wasn't rerun.

What this says:

- **Against heuristic opponents, the strategy beats every team.** planner-list-mixed wins
  97.5%, within 1 point of the oracle. Its worst matchup is #32 Cramorant / Marowak /
  Tinkaton, at 0.75. The same team played by the baiter heuristic wins only 69% and fails to
  beat 13 teams. These are wins against the heuristics, though, which the planner models
  exactly (see the 3v3 results).
- **Against an equally strong opponent, #25 still wins about 61–64%,** but nothing found beats
  all 47. It beats 31–32. The hardest are #29 Morpeko / Florges / Mimikyu, #4 Charjabug /
  Cradily / Empoleon and #17 Mimikyu / Sableyeˢ / Tinkaton, each won under a third of the time.
- **Knowing the list pays** against the heuristics: 4 points over the format prior (0.959 vs
  0.916).
- **The learned opponent doesn't help against a planner.** On our side it scores 0.608 against
  0.639 without it, within noise. That's expected, since the opponent here is a planner and not
  someone like your recorded opponents.
- **A better planner helps both sides.** Each improvement (waiting, catching, timing, farming
  down) improved the opponent planner as much as ours. Against an equally strong opponent, the
  best team's win rate fell from 0.72 with the earliest planner to about 0.6, so team choice
  matters less once both sides play well.

## Your battles, replayed

Your recorded battles are in two files, with species only and lead first: no recording names
or screen text.
- `data/mega_great_league_my_battles.csv` has each battle's two teams. Pokémon you didn't bring
  out are filled in from your usual team.
- `data/mega_great_league_faced_teams.csv` has the distinct teams: your 4, and the 63 full
  teams you faced. It leaves out 8 battles where fewer than three opponents were seen, and 1
  misread.

They're simulated as Mega Great League battles with PvPoke's recommended movesets, since the
table lists species only.

**Every team against every other** (`top_teams rank --pool all`): PvPoke's 48, your 4, and the
63 you faced, with heuristic play.

| Rank of 115 | Team | Win rate |
|---|---|---|
| 1 | Forretressˢ / Carbink / Marowak (faced) | 0.717 |
| 2 | Sandslash (Alolan) / Marowak / Carbink (faced) | 0.696 |
| 3 | Turtonator / Mimikyu / Forretressˢ (faced) | 0.684 |
| 4 | #25 Thievul / Cramorant / Stunfisk (PvPoke's best) | 0.664 |
| 7 | **Nidoqueen / Mandibuzz / Clodsire (yours)** | 0.640 |
| 63 | **Altaria / Melmetal / Mimikyu (yours)** | 0.489 |
| 88 | **Thievul / Blaziken / Jumpluff (yours, the most used)** | 0.448 |
| 109 | **Blaziken / Jumpluff / Fearow (yours)** | 0.350 |

**Each battle replayed with the planner on your side** (`python3 -m experiments.my_battles
--games 4`). In each of the 63 battles with a full opponent team, your team that day plays that
day's opponent. It's replayed 4 times against each heuristic style and 4 times against the
planner, from both sides. Your side is the final planner, `planner-list-mixed`, and so is the
opponent planner. Each knows only PvPoke's list, not your opponents. The baiter heuristic plays
the same games for comparison. A battle counts as won if more than half its replays are wins,
and as a split if exactly half are:

| Your side played by | vs heuristic opponents | vs the planner |
|---|---|---|
| **planner** | **wins 59 of 63** (0.834 ± 0.012) | **wins 21, splits 20** (0.498 ± 0.031) |
| baiter heuristic | wins 34 of 63 (0.548 ± 0.016) | wins 4, splits 6 (0.188 ± 0.025) |

| Your team | Battles | Planner vs heuristics | Planner vs the planner |
|---|---|---|---|
| Thievul / Jumpluff / Blaziken | 34 | wins 32 (0.82) | wins 11 (0.48) |
| Altaria / Melmetal / Mimikyu | 23 | wins 21 (0.84) | wins 6 (0.48) |
| Nidoqueen / Mandibuzz / Clodsire | 4 | wins 4 (0.97) | wins 3 (0.78) |
| Blaziken / Jumpluff / Fearow | 2 | wins 2 (0.75) | wins 1 (0.50) |

What this says:
- **Against simple opponents, the planner wins nearly all of your battles:** 59 of 63, where
  the baiter heuristic playing the same teams wins 34.
- **Against an equally strong opponent, your teams now break even.** With the planner on both
  sides, your side wins 0.50 of the replays. With the planner before farming down and the
  learned opponent, it won 0.41. The shift is about two standard errors. It doesn't hold with
  your real movesets, though. Replayed from the local Battle Turns export with the movesets your
  buttons showed, the planner on your side still loses the even matchup, about as often as
  before. So the break-even depends on PvPoke's recommended movesets, or is partly noise.
- **Nidoqueen / Mandibuzz / Clodsire is your strongest team here.** It ranks 7th in the round
  robin and does best against the planner too (0.78). It's also your least used.

These are simulations, with PvPoke's recommended movesets. Some battles may have been in other
formats, such as testV3 in the Fantasy Cup. Against the planner, each battle has only 4
replays, so per-battle rates are coarse. The full table is in `results/my_battles.txt`. A
second set of experiments uses the local Battle Turns export: your real movesets, real
results, and the opponents' recorded decisions (`experiments/recorded_battles.py`,
`experiments/recorded_paths.py`). Its output names your recordings, so it stays on the Mac.

## Decision regret on your recorded battles

`python3 -m experiments.regret --rollouts 128` scores your real decisions, like a chess engine's
accuracy score. Each recorded battle in the local Battle Turns export is rebuilt at the start of
every turn where you decided something:
- HP, rebuilt from the recorded moves, and energy, buffs, shields and switch timers;
- whether the opponent was mid fast move;
- what each side had seen so far.

The planner's belief is fed everything you'd seen up to then, so it knows what you knew. It then
estimates each option's chance of winning by rollouts:
- *act*, on a free turn: fast move (a hold, if you could have thrown), each charged move you
  could afford, or each switch;
- *shield*, when they threw at you: shield or not;
- *replace*, after a faint: who comes in.

Regret is P(win) with the planner's best option minus P(win) with yours. Half the rollouts pick
the best option and the other half score both, so noise doesn't inflate the regret. The output
gives mean regret and the share of blunders (over 5 points) for each kind of decision, total
regret per battle split by whether you really won, and the costliest decisions. It names your
recordings, so it stays on the Mac.

**Rebuilding the recordings right mattered most.** At first the planner was strongly
overconfident: in positions it called nearly lost, you went on to win close to half the time.
Most of that came from the rebuilt states, not the planner. Three problems in
`battle_turns.py`, now fixed:
- *HP drifted.* The damage formula uses PvPoke's default IVs, and the export misses some hits,
  so rebuilt HP hit 0 for Pokémon that were still in (in most battles) or left a third of it
  when they really fainted. Each faint is now an anchor: a Pokémon's damage is scaled so its HP
  reaches 0 on the turn it fainted. Until then it keeps at least 1 HP.
- *Faints were missed.* The export often records a faint and its replacement as a plain
  switch. In most of the battles you lost, one of your faints was missing, so your last
  Pokémon always seemed to have a teammate behind it. A switch marked "(0 turns)" without a
  charged move just before can only be a replacement, unless that Pokémon comes back later.
  The losing side's three all fainted. With both rules, nearly every battle's faints fit its
  result, up from fewer than half.
- *The active column lags.* On a turn with a switch, it can still show the Pokémon that left,
  and the rebuild switched it back in for a turn. The recorded switch now wins.

With those fixed, the opponent model fits better on every part. The planner's raw estimates
also beat always guessing your win rate.

**Calibration by stage.** At 3v3 the estimates say little: it's too early to call a battle,
and they're overconfident there. After the first faint they say much more. Where the planner
called a 2v1 or 1v2 lost, you never won. So `regret.py` corrects the estimates with a separate
Platt fit for each stage: P(won) = σ(a + b·logit(estimate)), for 3v3, one down, and later. It
uses 5-fold cross-validation by battle. Everything is reported twice, as estimated and as
corrected, with tables by stage: Brier score, and how often a position called lost (under 0.1)
or won (over 0.9) went the other way. The output lists those positions.

The confident misses that remain cluster in a few battles, and the ones checked are data:
- Galarian and regular Stunfisk show the same name on screen, so the export can't tell them
  apart. That turns a winning matchup into a losing one.
- Some opponents' Pokémon hit harder than default IVs allow.

Read regret as regret by the planner's model of the battle, not ground truth.

**Win conditions.** On every free turn, `regret.py` also rolls out two lines a single action
can't show:
- *farm down:* fast moves until their Pokémon goes, banking energy;
- *catch:* stay free and switch the turn they throw, with each Pokémon on your bench.

It lists the turns where a line beats every single action by over 10 points. Farming down is
rare, about 1% of your free turns, but where it shows up it's worth a lot. On nearly all of
those turns you were fast moving, so the line was probably your plan. Those turns are still
scored as plain fast moves, which overstates the regret on them. A catch almost never stands
out this way, because the planner already weighs catches every turn.

**More rollouts where it's close.** `--adaptive CAP` starts each decision at `--rollouts` and
keeps doubling, up to CAP rollouts. It stops when the gap between your choice and the best
other option is more than 2 standard errors either way, or is known to within a point. Each
decision then records its rollouts, the gap and its standard error. The report adds *not
worse*: the share of decisions where your choice isn't clearly (by 2 standard errors) worse
than the planner's best. That replaces an arbitrary "within a few points" with a measured one.
- **Regret at a fixed count is conservative.** The half that picks the best option sometimes
  picks a worse one by chance, and the other half then scores a smaller gap than the real one.
  With up to 2,048 rollouts, your mean regret and blunder rate both rise a little: about one
  blunder in five, up from one in six.
- **Agreement doesn't move.** The planner still agrees with about half of your decisions. Its
  disagreements aren't rollout noise, though about two in five of them are too close to call.
  About seven in ten of your decisions aren't clearly worse than its best.
- **Most decisions settle at once.** More than half need only the first 128 rollouts, and about
  one in ten reaches the cap. Those are genuinely close calls.

`--planner pomcp` scores decisions with POMCP instead (below).

## A model of your opponents, learned from your recordings

The heuristic styles follow fixed rules, so they can't capture decisions that depend on what
just happened. `python3 -m experiments.opponent_model` instead learns how your recorded
opponents really play. Each of their decisions in the local Battle Turns export becomes a case:
the battle rebuilt at that turn from their side, and what they did. Four small models are
fitted with an L2 penalty:

| Part | Decision | Model |
|---|---|---|
| shield | shield your charged move or not | logistic |
| throw | hold, throw the cheaper move, or throw the bigger one, with energy for the cheaper | softmax over the moves they can afford |
| switch | switch or stay, on a free turn when they could switch | logistic |
| pick | which Pokémon they bring in, on a switch or after a faint | conditional logit |

The features cover the situation and its history:
- HP, shields, and Pokémon left on each side;
- the HP left on their bench, and the matchup;
- your energy, whether your charged move is ready, and whether your fast move lands soon;
- whether a hit knocks out, and whether it's a bait;
- whether their last throw was shielded, and whether they shielded the last one they could;
- charged moves thrown and taken;
- for switches, how much better their best Pokémon in the back matches up, whether a switch is
  free right now, and whether the matchup just started.

Five-fold cross-validation by battle compares the model with the four styles and with base
rates. The model has the lowest held-out log loss on all four parts; on most of them the margin
is small. On throws the styles do much worse than base rates: people hold far more often than
any style does. What the model picks up:
- **Timing:** they throw when your fast move is about to land.
- **Planning ahead:** they shield less with a healthy bench.
- **Switching:** they switch more out of a bad matchup and when your charged move is ready.
- **Picks:** they bring in the better matchup but the lower-HP Pokémon, keeping the healthy
  one for last.

The cases and the fitted model (`data/local/opponent_model.json`) stay on the Mac. So the
`-mixed` and `-learned` planners run only where the model has been fitted. Anywhere else they
stop with a message to run `experiments.opponent_model` first.

**In the planner**, "learned" is a fifth opponent type next to the four styles:
- *In the belief*, each particle with that type is reweighted by the model's probability of
  what the opponent did. That probability is read off the battle as the planner saw it at the
  start of the turn they chose in (`Belief.before_turn`), so the model sees the same energy,
  timing and history the opponent did.
- *In rollouts*, those particles play `opponent_model.Learned`.

Each recorded battle was scored with a model fitted on the other folds. On your recorded
opponents, the belief ends up putting most of its weight on "learned" in most battles. The
belief also now tracks the opponent's history (charged moves thrown and taken, and shields), so
determinized states, the full states it fills in for rollouts, carry it.

| Win rate vs | `planner-list` (styles) | `planner-list-mixed` (styles + learned) | `planner-list-learned` (learned only) |
|---|---|---|---|
| an opponent that plays like the model | 0.950 ± 0.012 | **0.973 ± 0.009** | 0.970 ± 0.010 |
| shielder | 0.967 ± 0.010 | 0.967 ± 0.010 | 0.785 ± 0.024 |
| baiter | 0.878 ± 0.017 | 0.905 ± 0.017 | 0.702 ± 0.024 |
| nuker | 0.915 ± 0.015 | 0.912 ± 0.016 | 0.763 ± 0.025 |
| casual | 0.957 ± 0.011 | 0.952 ± 0.012 | 0.882 ± 0.018 |
| `planner-list` | — | **0.554 ± 0.020** | 0.453 ± 0.020 |

The table covers 150 random pairs of listed Mega Great League teams, played from both sides,
and 250 pairs for the last row. It uses the final planner, farming down included, and the
model fitted on the rebuilt recordings described under decision regret.

What it shows:
- **Against an opponent that plays like the model,** the mixture beats the styles planner
  (+0.023 ± 0.013, paired).
- **Against the styles themselves,** the differences are all within noise.
- **Head to head,** the mixture now beats the styles planner, 0.554 ± 0.020. Before the rebuild
  fixes and farming down it was even (0.515 ± 0.019).
- **Relying on the learned model alone is a mistake.** Against the styles it loses 0.08 to
  0.18, and it loses to the styles planner head to head, because it no longer recognizes
  simpler opponents.

### Learning from the games you play against it

`python3 -m experiments.opponent_model --arena` also fits on the battles you played in the arena.
Each one is replayed exactly from its record. Every decision you made becomes a case, read off the
battle as it was at that moment, so there's no rebuilding from screen reads as with Battle Turns.
To the bot you're the opponent, so this teaches its learned opponent how you play.

`--arena-side bot` learns from the bot's own decisions instead, and `--arena-side both` from both.
The cross-validation report covers the combined cases, and the refitted model is saved where the
planners load it. Only the planners that weigh the learned opponent use it: `planner-mixed`,
`planner-list-mixed` and `pomcp-list-mixed`. Restart the arena to play against the refitted model.
Running it again without `--arena` refits on the recordings alone.

## Top players, from a tournament stream

The Pokémon GO Day 2 stream of the 2027 Gdańsk Regional Championships shows both players'
phones side by side. Each phone, cropped out of the stream, was read by ManGo like one of your
recordings and exported by battle-turns. `scripts/stream_fixtures.py` gathers the reads, which
stay local. Games with Dunsparce are left out, as you asked, and so are games the stream joined
late, which leaves 31 games. Each phone is one player's battle, so a top player's decisions are
scored from their own screen, the same way yours are.

Having both phones allows some cleaning:
- **Results.** Many views miss the results screen, so the other phone's result is used, flipped.
  Two games where both phones claimed the win are left without a result.
- **Forms.** One phone can only guess the opponent's form from the moves it saw: a Weather Ball
  doesn't say fire or ice. Where it names a different form from the one on the opponent's own
  screen (Shadow Ninetales for Alolan), that view is set aside.
- **Species.** Poliwrath, Ursaluna and Lokix were added to `great_league.json`, with every
  existing entry unchanged. One view with a name the data lacks (a misread) is set aside.

That leaves 59 player views of 32 battles. Fewer than half have a result, because the stream
often cuts away before the end. These are Great League battles, and the belief over a top
player's opponent uses the ordinary Great League prior, not the open team sheets. Yours are
Mega Great League, so the two sets aren't played under quite the same conditions.

**Regret** (`python3 -m experiments.top_players regret`) is the same measure as for your
battles: same planner, same rollouts. It's shown side by side by stage and by decision type,
with intervals from resampling whole battles.
- **Overall, the top players and you look the same** by the planner's measure. Mean regret,
  blunder rate (about one decision in six) and agreement (about half) all match.
- **At 3v3, the top players blunder less,** by about 5 points, though the interval just reaches
  zero. Later in the battle they're no better by its measure.
- **Switching is where they part.** The planner agrees with only about a fifth of the top
  players' switches, against half of yours, and scores them as costlier. That's the one clear
  difference. Most are lead switches in the first three turns, where the planner would usually
  have stayed in. The planner may undervalue what a lead switch buys, or it may be right.
- **So the planner's judgment doesn't track expertise here.** Top players don't agree with it
  more than you do, and its blunders aren't what separates them from you.
- **The results can't yet say who was right.** Where top players went against the planner, they
  won about as often as it predicted for the choice they made, the same as where they agreed.
  The same holds for you. With results for only 15 games, the interval is too wide to settle
  it either way.
- Where it called a choice a blunder, players won somewhat more often than it predicted. That
  holds for you and the top players alike, which hints that its blunder calls are too harsh,
  but it's within noise.

**With more rollouts** (`--adaptive 2048`), the picture is the same, but sharper:
- **Overall,** the two sets still match on regret, blunders, agreement and not worse.
- **The top players' edge at 3v3 now clears zero,** and so does a new one on throws, where they
  blunder about half as often as you. Neither holds when POMCP does the scoring (below).
- **The switching gap widens.** The planner can't tell fewer than half of the top players'
  switches from its best, against two-thirds of yours.
- **Who was right, for you.** Where you went against the planner, you won more often than it
  predicted for your choice. Where you agreed, you won a little less often. The difference
  just clears zero, where at 128 rollouts it was within noise. It hints that the planner
  undervalues the choices you make against it. For the top players it's still within noise.

**Your opponent model on top players** (`python3 -m experiments.top_players model`). The model
fitted on your opponents is scored on the top players' decisions. Next to it are the same
model refitted on the top players (5-fold, by battle), one fitted on both, the styles and the
base rates.
- **Shields and throws transfer.** Your model predicts the top players' shields and throws as
  well as a model fitted on them, and better than the base rates and the styles. Fitting on
  both is a little better still for shields. Top players shield less than your opponents,
  about a third of the time against over two-fifths, and hold a little more.
- **Switches don't transfer.** A switch is a once-a-battle decision. The 45-second timer
  outlasts the rest of most battles, so nobody in either set ever got a second chance to
  switch. That's why the rate per free turn is low, about 4%. It doesn't mean there's nothing
  to learn: a switch model fitted on the top players beats their base rate. Yours is slightly
  worse than that base rate, because it expects switches later in the battle than top players
  make them. Telling the model the turn (the opening turns, or how far in) didn't help either set.
- **Picks are too few to say.** Your model gets about half of the 87 picks right, like a coin
  flip, and the styles' best-matchup rule about 60%. With so few, that's within noise
  (± 5 points).

So the planner's learned opponent is fine for top players' shields and throws. Their switches
and picks would need their own data, which means more games.

## Looking further ahead: POMCP

The rollout planner values each option as "this now, then the rollout policy". So it
undervalues an option that pays off only if you play well afterwards, like a lead switch that
sets up a bait. More rollouts don't fix that: they make the estimate less noisy, not less
biased. `pomcp.py` keeps the rollout planner's root and grows a search tree below it (POMCP,
Silver and Veness, 2010):
- **The root is unchanged.** Every option is played on the same sampled hypotheses and seeds
  each round, and the same test against the default picks one. Only your later decisions
  change. They follow a tree, one per option, and then the rollout policy once they leave it.
  With `depth=0` it's exactly the rollout planner, and a test checks that.
- **Nodes are the decisions that matter.** That means a free turn with a charged move
  affordable, a switch moment or catch window, a shield prompt, or a replacement. Between them,
  it fast moves. The tree goes 8 decisions deep by default.
- **Observations are coarsened,** so similar positions share a node. The tree sees who's in,
  shields, HP in quarters and Pokémon left, plus which charged moves are affordable and whether
  a switch is possible or their throw is near.
- **The opponent is simulated** by each particle's style or the learned model, as in rollouts.
  So this is planning against the belief, not a game-theoretic search.
- **The tree starts as the rollout policy.** Actions are picked by PUCT, as in AlphaZero, with
  half the prior on the rollout policy's choice. An action not tried yet counts as a little
  worse than the node's average. Plain UCB1 instead tries every action once at every node.
  With a few dozen visits a node, those tries (a random switch, say) dragged down the value of
  the option above them, and it played worse than the rollout planner.

The players are `pomcp`, `pomcp-mixed` and `pomcp-list-mixed`: the planners of those names,
with the tree. `--rollouts` still counts rounds, and each root option is played once a round,
so the cost per decision is about the same.

Head to head against the rollout planner, on random pairs of listed Mega Great League teams,
each played from both sides. Each player's list prior leaves out its own team.
(`python3 -m experiments.head_to_head pomcp-list-mixed planner-list-mixed --pairs 150 --rollouts 12`):

| Rounds per decision | Team pairs | `pomcp-list-mixed` vs `planner-list-mixed` |
|---|---|---|
| 12 (default) | 150 | **0.568 ± 0.026** |
| 48 | 100 | 0.550 ± 0.032 |

At the default 12 rounds, the tree wins clearly. At 48 the edge is about the same, but with
fewer pairs it's within noise.

**Unlisted teams.** In those games, the opponent's team is always on the list the belief knows.
Most real opponents' teams aren't. With `--unlisted`, both teams are left off both lists. On the
same 150 pairs, the tree then wins 0.535 ± 0.024. The edge is smaller, but the drop is within
noise.

**Its settings** go in the player name after a colon, as in `pomcp-list-mixed:depth=4,lean=0.75`:
- `depth`: how many decisions deep the tree goes;
- `c`: how hard it explores;
- `lean`: the prior on the rollout policy's choice;
- `fpu`: how much worse an untried action counts.

Changed one at a time from the defaults, on the same 150 pairs at 12 rounds, against
`planner-list-mixed` (each ± about 0.026):

| Setting | Win rate at each value (default in bold) |
|---|---|
| `depth` | 2: 0.522 · 4, **8**, 16: 0.568 |
| `lean` | 0.25: 0.497 · **0.5: 0.568** · 0.75: 0.533 |
| `c` | 0.5: 0.550 · **1: 0.568** · 2: 0.513 |
| `fpu` | 0: 0.575 · **0.1: 0.568** · 0.3: 0.515 |

- **At 12 rounds the tree is shallow.** Depths 4, 8 and 16 play exactly the same games, because
  a dozen simulations per option never get deeper than 4 decisions. Cutting it to 2 loses most
  of the edge.
- **The defaults sit at about the peak.** A prior that leans less on the rollout policy, or
  harder exploration, costs the most. So does counting untried actions much worse, which delays
  trying the alternatives. `fpu=0` is a hair better than the default, but within noise. The
  best of nine variants on the same games would overstate any gain, so the default stays.

**Against the heuristic styles** (the 3v3 tournament above, the same 150 games × 2 sides for
every player):

| Player | Win rate | vs shielder | vs baiter | vs nuker | vs casual |
|---|---|---|---|---|---|
| `planner` | 0.830 ± 0.022 | 0.853 | 0.757 | 0.829 | 0.878 |
| `pomcp` | 0.802 ± 0.023 | 0.838 | 0.696 | 0.776 | 0.890 |
| `planner-mixed` | 0.827 ± 0.022 | 0.824 | 0.797 | 0.816 | 0.866 |
| `pomcp-mixed` | 0.832 ± 0.022 | 0.882 | 0.730 | 0.822 | 0.890 |

The tree doesn't help here. `pomcp` does a little worse than `planner`, mostly against baiter,
by about one standard error, and `pomcp-mixed` matches `planner-mixed`. These styles are weak
and predictable, so the rollout policy's follow-ups are already good enough against them.

**Your battles, replayed** (`experiments.recorded_battles --players planner-list-mixed
pomcp-list-mixed`). Your 64 battles were played with your real teams and movesets, 8 times
each against each opponent. POMCP and the rollout planner finish level, both against the
planner and against the planner copying your real opponents' decisions. Nearly all of those
battles are contested, so the teams aren't deciding them. That falls about two standard errors
short of the head-to-head edge. Unlisted teams may explain part of the gap, and noise the rest.

**As a measuring stick** (`--planner pomcp` in `regret.py` and `top_players.py`). Compared
with the rollout planner at the same precision (`--adaptive 2048` for both):
- **Its estimates are noisier,** so decisions take more rollouts to settle. About one in five
  reaches the cap, twice as many as with the rollout planner. At a fixed 128 rollouts its
  regret looked about half the rollout planner's. Much of that was the noise, which shrinks
  split-half regret by itself.
- **It's milder.** At equal precision, mean regret is about a quarter lower for both sets, and
  agreement is unchanged at about half.
- **On the top players' switches,** it puts about a third less cost, and the gap with yours is
  within noise. It still agrees with fewer than a third of them, so it mostly still disagrees
  with their lead switches.
- **The top players' small edges don't survive the change.** Their lower blunder rates at 3v3
  and on throws disappear, and a new one shows up on shields. The only difference between the
  two sets that holds under both planners is switching.
- **Who was right, for you:** the same as with the rollout planner. Where you went against it,
  you won more often than it predicted, and the difference clears zero. For the top players
  it's within noise. So both planners undervalue the choices you make against them, but not
  the top players'. One guess at why: you know how players at your rating actually play, and
  the belief about them doesn't capture all of it.

**Against real results** (`python3 -m experiments.top_players compare rollout:128:2048
pomcp:128:2048`). Each planner's chance of winning for the choice the player made is scored
against who really won, on the same decisions, by stage, with intervals from resampling whole
games. *Ranking* (AUC) is the chance a position from a battle that was won gets a higher
estimate than one from a battle that was lost. Calibration doesn't affect it. *Brier* is the
squared error, both as estimated and after the per-stage calibration. The `regret` report ends
with the same check for its own planner.
- **POMCP ranks real positions better** on both your battles and the top players'. The margin
  is small but clears zero on both, and most of the gain comes late in battles.
- **After calibration, its error is a little lower too,** on both sets. As estimated, its
  numbers are no better calibrated than the rollout planner's.
- **More rollouts don't help the rollout planner on any of these.** Its errors are bias, not
  noise, and bias is what the tree addresses.

So POMCP is the better judge of real positions, and it beats the rollout planner head to head.
It isn't the default, because it doesn't win more of your replayed battles or more games
against the heuristic styles.

## Why you beat it, and two things that didn't fix it

In your first 12 arena games after the rule fixes you won 10. Replaying them with a copy of the bot
watching from its side shows why: it's badly overconfident. Early in a battle it expected +0.30 on
average (−1 a sure loss, +1 a sure win), about a 65% chance, and the real result was −0.67. In one
game it rated itself +0.93 halfway through, and lost. Its rollouts play you as one of the four
heuristic styles (it settled on nuker), so it picks moves that only pay off if you misplay: baits
that can't be its big move, cheap hits into a resist, constant switching.

Two changes, both in `planner.py` and off by default:
- **"mirror" opponent** (`styles=("mirror",)`): the rollouts play you as the planner's own default
  policy, the credible-bait baiter with throw timing and catching, instead of guessing a style.
- **Exact endgame** (`endgame=True`): with one Pokémon left on each side, the rest of the battle is
  a one-on-one game with nothing hidden but their unseen moves. `duel.py` solves it exactly, by
  backward induction over HP, energy, shields and buffs, with a mixed equilibrium on turns where both
  sides choose at once. The bot plays that solution (their moves as seen, the rest from the belief),
  which assumes only that they play their best. Pokémon whose form changes mid-battle are left to the planner.

`planner-list-mirror` has both. Measured:

| | Current bot (`planner-list`) | Mirror + endgame |
|---|---|---|
| Your 12 games, early: expected | +0.30 | +0.10 |
| Your 12 games, early: what happened | −0.67 | −0.67 |
| Head to head against `planner-list`, 150 pairs × 2 sides | — | 0.428 ± 0.026 |

Mirror alone also scores 0.428 ± 0.026, and the endgame alone 0.515 ± 0.026. So the mirror makes the
bot less overconfident against you but nowhere near right, and it loses to the current bot. A
single fixed opponent policy is too narrow a model: the four styles at least spread its bets. The
endgame makes no measurable difference. Neither is the arena's default.

**What else was wrong.** Looking at games you won showed two more wrong assumptions, now fixed:
- **That your team is on PvPoke's list.** `planner-list` took it as certain, so with only your
  Thievul seen, it was 91% sure your back line was Cramorant and Stunfisk (the 3 listed teams with
  Thievul), when it was Shadow Blaziken and Jumpluff. Of the 63 teams in your recorded battles, 1
  is exactly a PvPoke top team and 9 share two Pokémon with one. `TeamListPrior` now has a
  `listed_share`, the chance their team is on the list at all; the arena uses 15%, and its team
  guess covers all 222 Pokémon in the data (your Shadow Blaziken ranks 247th, outside the top 100
  it drew from). On the game in question, staying in with Fearow went from +0.89 to +0.05.
- **That nobody farms down.** No style ever held its energy to farm a Pokémon down, so the bot
  let your Thievul farm its Fearow and walk away with 42 energy. Every rollout policy now farms
  down when it's plainly right (`planner._Farmer`): no shields left, and fast moves finish their
  Pokémon before it can afford a charged move.

## A bot that doesn't guess how you play

`equilibrium.py` (`equilibrium-list` in the arena) assumes nothing about your play, only that you
make the best reply:
- **Each free turn is a small game.** Rows are its options (fast move, each charged move it can
  afford, switching or staying free when it matters); columns are yours (fast move, your cheaper or
  bigger charged move if your counted energy allows, a switch). Each pair is played out from the
  battle as it stands, both sides then on the same default policy with 10% random choices, and
  the game is solved for its equilibrium (`solve_game`, a small linear program). It plays the
  equilibrium mix, so when baiting is right some of the time, it baits some of the time.
- **It shields blind.** Like you, it doesn't know which move is coming: the moves you could have
  thrown, by your counted energy, against shielding or not, solved the same way. In its play-outs
  both sides shield as if the hardest-hitting move the thrower could afford were coming.
- **Its belief only tracks your team.** Its one opponent "style", `none`, is uninformative, so
  your decisions never reweight anything; only what you reveal does.

Against the current bot, on listed teams (150 pairs × 2 sides, both at 12 rollouts, before the
farming and team-list fixes):

| Variant | Score |
|---|---|
| As first built (deterministic play-outs) | 0.332 ± 0.027 |
| 10% random play-outs (now the default) | 0.380 ± 0.024 |
| … and keeping its default unless the equilibrium is clearly better | 0.383 ± 0.029 |
| … and knowing which move is coming when it shields (a diagnostic) | 0.395 ± 0.028 |

It's still weaker, for two reasons. Only the current turn is solved as a game; everything after
comes from the fixed default, and that's most of a battle. And bot against bot flatters the
current planner: the equilibrium bot plays its baiter-like default most of the time, which is one
of the styles the planner models, so the planner reads it well. Shielding blind costs it about 1
point. How it does against you only your games can tell.

## Holding a knockout for extra farm (CMP)

What you and other top players do: when your charged move would knock out their Pokémon for sure
(no shields left, not their last), keep fast moving until the last turn you can still throw first,
banking energy for your next matchup while theirs goes down with their Pokémon. "First" counts
charge move priority (CMP): when both throw on the same turn, the higher Attack stat goes first
(without shadow bonus or buffs), and a
knocked-out Pokémon's move is canceled, so the player who wins CMP can wait until the very turn
they could throw. The engine already resolved CMP that way (`Battle.wins_cmp`); no player used it.

In your 19 arena games, replayed: you had 58 chances to hold a knockout safely (they couldn't
throw first, and their fast moves couldn't knock you out before your throw) and held 49. In 20
of those the bot could have switched out to save its Pokémon; it never did. The bot had 8 such
chances and held once.

Now (`planner._Holder`, `sure_hold`):
- **Both sides in every play-out hold**, the planner's and the equilibrium bot's alike, since that's
  playing well, not a style. So the bot expects you to hold, and reads your energy and throw
  timing that way.
- **The bot holds itself.** When the hold is safe on each of the likeliest versions of your side
  (your moves decide when you can first throw) and you can't switch out, it holds without
  rollouts: holding can't be worse there. When you could switch out, holding is its default and the
  rollouts decide.
- **Holding a knockout tells the belief nothing.** Every style throws a sure knockout, so before,
  your fast moving with a knockout in hand read as "they don't have that move".

Bot against bot, the planner with holds scored 0.522 ± 0.023 against the same planner without them
(150 pairs of listed teams × 2 sides, 12 rollouts): about even, within one standard error. A hold
banks a few energy for the next matchup, which decides a game only now and then.

## A tournament, and a bot that searches your decisions instead of guessing them

**Method.** A round robin: every bot against every other on the same random pairs of PvPoke's
listed teams, each pair played from both sides (so neither bot gets the better team or seat), all
at 12 rollouts per decision, then the best checked on fresh team pairs and against two held-out
opponents that none of them was built around: `learned-player`, which plays every decision as the
model learned from your recorded opponents samples it (situational, like a person), and
`style-per-decision`, which draws one of the four styles fresh for every decision, so no type holds
for the battle. The fixed styles were dropped from the field: they are exactly the opponents the
style-belief bots assume, so scores against them flatter those bots.

**The planners against each other** (100 pairs × 2 sides per matchup; average over the six others):

| Bot | Average | Weakest matchup |
|---|---|---|
| `pomcp-list-mixed` | 0.554 ± 0.014 | 0.48 |
| `planner` (no team list) | 0.537 ± 0.013 | 0.47 |
| `planner-list` | 0.535 ± 0.013 | 0.47 |
| `planner-list-mixed` | 0.534 ± 0.013 | 0.49 |
| `planner-list` before farming down and holding | 0.476 ± 0.014 | 0.42 |
| `planner-list-mirror` | 0.452 ± 0.013 | 0.42 |
| `equilibrium-list` | 0.412 ± 0.013 | 0.34 |

Knowing PvPoke's list barely mattered even though every team came from it, farming down and
holding knockouts were worth about 6 points, and the bots that make no type assumption came last.
Every bot beat both held-out opponents 0.69–0.98, so those mainly measure how well a bot punishes
weak play.

**Why the style bots still play well.** Most of their strength is the search, energy counting,
timing, catching, farming and holding, not their model of you; four styles with 10% randomness each
spread their guess of your reply widely; and they keep their default unless the rollouts clearly
favor another move. Where the type does bite is baits: in their rollouts only the shielder and
casual styles ever fall for one, so a belief leaning that way makes even an unbelievable bait (a
16-damage Bone Club with Shadow Bone out of reach) look worth throwing.

**The mirror bot's problem was certainty, not its idea.** It assumes you play like its default, but
exactly: one predicted reply (it was sure you'd catch Ninetales's Weather Ball with Cramorant, so it
threw Energy Ball into your Melmetal). With 20% of its predicted replies random (`mirror_eps`), on
the same pairs: 0.452 → 0.535 ± 0.017 against the six (+0.083 ± 0.022 paired), and 0.90 → 0.98 and
0.83 → 0.93 against the held-out opponents, level with the style bots. That is
`planner-list-mirror-20`.

**Quantal response didn't rescue the equilibrium bot.** `quantal-list` solves each turn as a game
in which you pick each option with probability ∝ exp(λ × its value to you) (`solve_logit`), not
always your best. Against the 20% mirror, `planner-list`, `pomcp-list-mixed` and `equilibrium-list`
it averaged 0.38 (λ 3), 0.35 (λ 10) and 0.33 (λ 30). Treating your reply as random (λ 0), anchoring
on its default, matching the mirror's rollout randomness and adding the exact endgame moved it by
at most 5 points; removing its rollout randomness cost 9; and at 48 rollouts for everyone it was no
closer (0.40 and 0.45 against the mirror and `planner-list`). Solving one turn and scripting the rest
is the weakness, not noise and not the model of you.

**A tree over your decisions too** (`pomcp.POMCPBoth`). POMCP's tree covers the bot's own later
decisions; its opponent came from the style model. Here a second tree covers yours: your
charged-move decisions in its simulations (fast move or throw, which move, shield or not, without
knowing which move is coming) come from the search, choosing what's worst for the bot, so it works
out your best replies along with its own. Each tree is keyed by its own side's view, so no choice
depends on one made the same turn. The rest of your play is the 20% mirror's default, and its own
shields are blind too (each simulation draws the move you threw from what your counted energy
allowed). `pomcp-list-both-all` also searches your switches, waits to catch a throw, and picks.

| Bot | vs 20% mirror | vs `planner-list` | vs `pomcp-list-mixed` | Average | vs `learned-player` | vs `style-per-decision` |
|---|---|---|---|---|---|---|
| `pomcp-list-both`, first 60 pairs | 0.575 | 0.558 | 0.583 | 0.572 ± 0.026 | | |
| `pomcp-list-both`, 100 fresh pairs | 0.550 | 0.535 | 0.545 | 0.543 ± 0.019 | 0.953 | 0.943 |
| `pomcp-list-both-all`, first 60 pairs | 0.600 | 0.600 | 0.542 | 0.581 ± 0.029 | | |
| `pomcp-list-both-all`, 100 fresh pairs | 0.510 | 0.595 | 0.565 | 0.557 ± 0.018 | 0.915 | 0.877 |

Both beat all three of the strongest bots on fresh pairs, by more than two standard errors on
average, with no model of how you play. `pomcp-list-both` punishes weak play as well as the others;
searching your switches too (`-all`) makes it a little better head to head but worse against weak
opponents, as if it expects better switching than they manage.

*A later check (see "Is it the thinking time, or the second tree?") found that the second tree
isn't what wins: the same bot without it does as well. It also found that the older bots decide
shields knowing which move is coming, which these comparisons didn't allow for.*

**Other fixes along the way.**
- *Baits only toward a move worth shielding.* The default play baited whenever its bigger move was
  affordable; now only when that move is a knockout or 40% of your HP, and a Pokémon your next fast
  move knocks out throws its hardest hit.
- *CMP ties on screen.* A charged move thrown the same turn as the other side's records who went
  first and why (higher attack, or a coin flip), and which move never went off; the arena's shield
  sentence says who won CMP and, with ManGo info, whether your queued move knocks them out if you
  survive theirs.
- *CMP ties in the bots' shields.* Their shield rollouts dropped their own move queued behind a CMP
  tie they lost, so shielding a lethal hit never looked like it saved a knockout. `take_throw` plays
  the rest of the turn with it.

## The free switch after a charged move

In the game, a switch pressed during a charged move goes through the moment it ends, and both
players see it before the next move. The engine used to fake that by making a switch free on the
turn after a charged move. That was chosen at the same time as the other side's move for that
turn, so neither side saw it coming, and switching back in answer cost a turn.

Now every turn with a charged move, shielded or not, is followed by a pause (`Battle.pause`, a
step in which no time passes):
- either side can switch then for free, both choosing at once without seeing the other's choice;
- the Pokémon coming in plays the next turn, and both sides choose that turn seeing who's in;
- there's no pause after a turn where a Pokémon fainted: the next turn starts with its
  replacement in, and neither side switches for free;
- a side whose switch timer is still running isn't asked;
- any other switch costs the turn.

The bots decide the pause like any other decision. The planner and POMCP weigh switching against
staying with rollouts, the equilibrium bot solves it as a game against your switch, and the two-tree
bot's tree for you covers your pause switches only in `-all`. The heuristics switch there only at a
new matchup, as before. In six `pomcp-list-both` vs `planner-list-mirror-20` games, 19 of the 39
switches were free ones. A decision about who comes in after a faint now plays its rollouts on
from the end of that turn, through the pause, instead of replaying the turn (`Battle.finish_replace`).
Decision regret on your recordings treats a recorded "(0 turns)" switch as a free switch in the pause.

Results earlier in this README were run under the old rule. The arena's rules version is 4, so
its saved battles and record from earlier rules were cleared. (Rules version 5 dropped the pause
after a faint. Until then the side that didn't faint got a free switch there, and the runs below,
up to and including "Every bot shields blind", were played that way.)

**The top bots again, under the new rule.** This is a round robin of the five strongest bots on
the same 100 fresh team pairs and seeds as before (each pair from both sides, 12 rollouts). Row
bot's score against the column bot:

| | both | both-all | mirror-20 | list | pomcp-mixed | average |
|---|---|---|---|---|---|---|
| `pomcp-list-both-all` | 0.565 | — | 0.527 | 0.580 | 0.603 | **0.569 ± 0.016** |
| `planner-list-mirror-20` | 0.480 | 0.472 | — | 0.555 | 0.595 | 0.526 ± 0.016 |
| `pomcp-list-both` | — | 0.435 | 0.520 | 0.573 | 0.575 | 0.526 ± 0.016 |
| `pomcp-list-mixed` | 0.425 | 0.398 | 0.405 | 0.552 | — | 0.445 ± 0.016 |
| `planner-list` | 0.427 | 0.420 | 0.445 | — | 0.448 | 0.435 ± 0.015 |

Each cell is ± about 0.03. Against the three earlier bots, on the same pairs, the rule changed
little:
- `pomcp-list-both` went from 0.543 to 0.556 (paired change +0.012 ± 0.026);
- `pomcp-list-both-all` went from 0.557 to 0.570 (+0.013 ± 0.025).

The two had never played each other. `-all`, which also searches your switches (the free ones
included), beats `pomcp-list-both` 0.565 head to head, about two standard errors. Against the
held-out opponents, on the same pairs as before:
- `pomcp-list-both` scores 0.963 against the learned player and 0.925 against a style per decision
  (it was 0.953 and 0.943);
- `-all` scores 0.920 and 0.853 (it was 0.915 and 0.877).

So `-all` is the strongest against strong play and the weaker of the two against weak play.

Two arena fixes alongside it:
- When you win a CMP tie, the shield sentence says what your move did ("your Dive went first and
  they shielded it", or the damage).
- A faint line names what knocked it out.

## Is it the thinking time, or the second tree?

These runs use 100 more fresh team pairs (from 50000), unused before, at 12 rollouts unless a name
ends in `#N` (N rollouts). They're `experiments.round_robin` with `MATCHUPS`, reported by
`experiments.compute_tree_report`; the timing pass used 8 other pairs (from 40000).

**Thinking time.** Every game records each bot's time spent deciding. At 12 rollouts, the POMCP bots
take 3.3 to 3.5 s a game, `planner-list-mirror-20` 3.2 s and `planner-list` 2.6 s. So at equal
rollouts the two-tree bots don't think longer. Given about twice its thinking time (measured at
1.98 to 2.10 times `pomcp-list-both`'s), here is how each baseline does against the two-tree bots:

| Row bot (12 rollouts) | vs mirror-20 `#26` | vs `planner-list#31` | vs `pomcp-list-mixed#25` | Average |
|---|---|---|---|---|
| `pomcp-list-both` | 0.495 | 0.568 | 0.458 | 0.507 ± 0.019 |
| `pomcp-list-both-all` | 0.517 | 0.562 | 0.557 | 0.546 ± 0.022 |

Each cell is ± about 0.03. On the same pairs at equal rollouts, `pomcp-list-both` scored 0.480,
0.515 and 0.575 (average 0.523 ± 0.018). Twice the time helped `pomcp-list-mixed` against it
(+0.117 ± 0.048), but not the two planners (−0.015 and −0.052): +0.017 ± 0.026 on average. On these
pairs its edge over the 20% mirror at equal compute is gone (0.480 ± 0.028, where the 30000 pairs
gave 0.550 under the old rule and 0.520 under the new).

**The second tree.** `pomcp-list-one-blind` is `pomcp-list-both` without the tree over your
decisions, with everything else the same, its blind shields included.
- Head to head, `pomcp-list-both` scores 0.485 ± 0.032 against it.
- Against the three baselines, it does no better with the tree than without, on the same pairs:
  +0.003 against the mirror, −0.092 ± 0.044 against `planner-list`, +0.015 against
  `pomcp-list-mixed`; −0.025 ± 0.024 on average.

At 12 rollouts the second tree adds nothing measurable. What the two-tree bot has over the older
bots comes from the rest of it: POMCP's tree over its own decisions, and a model of you with no
type (its own default play, random a fifth of the time). Whether the second tree pays with a bigger
search is untested.

**Shields: the older bots know which move is coming.** The rollout planner and the POMCP bots built
on it decide a shield knowing which move it is: `planner-list`, `planner-list-mirror-20`,
`pomcp-list-mixed` and the rest. So do the heuristic styles and both held-out opponents. You don't,
and neither do `pomcp-list-both`, its controls, or `equilibrium-list`. That is worth a lot.
`pomcp-list-mirror-20` is a one-tree bot like `pomcp-list-one-blind`, except that it shields knowing
the move, and it beats both blind bots:
- `pomcp-list-both`, 0.610 ± 0.036;
- `pomcp-list-one-blind`, 0.580 ± 0.034.

Every comparison between the two-tree bot and the older bots gave the older ones that edge. So did
your arena games against them, until every bot was made to shield blind (next section).

## Every bot shields blind

A shield is now decided the way you decide it: knowing a charged move is coming, and what the
thrower could have afforded by its counted energy, never which move it is. The arena's bots version
is 2, so your record against them started over.
- **The styles** weigh the hardest hit the thrower could have thrown (`policies.blind_threat`).
  So a baiter shields a bait when the big move was affordable, and doesn't when it wasn't. Before
  this, no style ever fell for a bait.
- **The planners and POMCP bots** search the shield with each rollout drawing the incoming move
  from what that version of you could afford and would throw. `pomcp-list-both` already did this;
  now it lives in `Planner.shield`.
- **The endgame solver** shields as if your hardest affordable hit were coming.
- **The belief** reads your shields against the hardest hit it could have thrown (each charged
  event carries `worst_damage`).
- **The arena coach** gives one blind answer.

Two things are still informed:
- the learned opponent model (`learned-player`) uses features of the actual move, though it was
  fitted on people's blind decisions;
- the endgame solver models shields as seeing the move, so its throws undervalue baits a little.

**The top bots again, everyone blind.** These are the same 100 team pairs and seeds as the last
section (from 50000), at 12 rollouts. `experiments.blind_report` reports them. `pomcp-list-mirror-20`
is left out: shielding blind, it is the same bot as `pomcp-list-one-blind`.

| Row bot | both | both-all | one-blind | mirror-20 | list | pomcp-mixed | Average |
|---|---|---|---|---|---|---|---|
| `pomcp-list-both-all` | 0.585 | — | 0.573 | 0.603 | 0.620 | 0.637 | **0.604 ± 0.014** |
| `pomcp-list-both` | — | 0.415 | 0.573 | 0.557 | 0.600 | 0.557 | 0.540 ± 0.014 |
| `pomcp-list-one-blind` | 0.427 | 0.427 | — | 0.532 | 0.598 | 0.522 | 0.501 ± 0.015 |
| `pomcp-list-mixed` | 0.443 | 0.362 | 0.477 | 0.540 | 0.515 | — | 0.467 ± 0.015 |
| `planner-list-mirror-20` | 0.443 | 0.398 | 0.468 | — | 0.535 | 0.460 | 0.461 ± 0.015 |
| `planner-list` | 0.400 | 0.380 | 0.403 | 0.465 | — | 0.485 | 0.427 ± 0.014 |

Each cell is ± about 0.03. Against the held-out opponents (`style-per-decision` shields blind now):

| Bot | vs `learned-player` | vs `style-per-decision` |
|---|---|---|
| `pomcp-list-both` | 0.968 | 0.915 |
| `pomcp-list-both-all` | 0.960 | 0.850 |
| `pomcp-list-one-blind` | 0.953 | 0.900 |
| `planner-list-mirror-20` | 0.960 | 0.905 |

What changed, on the same pairs:
- **The older bots lost what knowing the move gave them.** `pomcp-list-both` went from 0.523 to
  0.572 against the three of them (+0.048 ± 0.025). Its gains were against the mirror (+0.077 ±
  0.038) and `planner-list` (+0.085 ± 0.043), not `pomcp-list-mixed` (−0.018). The bot without the
  second tree barely moved (+0.002 ± 0.027).
- **The second tree: the evidence is mixed.** Head to head, `pomcp-list-both` now beats the same bot
  without it, 0.573 ± 0.031; it was 0.485 when the styles in both bots' simulations shielded
  knowing the move. Against the four other bots, the tree adds +0.013 ± 0.023 on average, which is
  no clear effect.
- **`pomcp-list-both-all` is the strongest bot,** by a clear margin: 0.604 ± 0.014 on average, and
  it beats every other bot head to head (0.573 to 0.637). Its tree over your play covers your
  switches too, the free ones in the pause included. It is still the weakest of the four against
  `style-per-decision` (0.850), the opponent that switches and shields least like a planner.

The thinking times in this run doubled for every bot alike, because the Mac was short on memory for
part of it. So they aren't comparable with the last section's seconds.

## Final results

These are the final rules: arena rules 5 and bots 2. Every bot shields blind, and every charged
move is followed by a free switch, except after a faint. The runs use the same 100 team pairs and
seeds as the last two sections (from 50000), at 12 rollouts. `experiments.final_report` reports them.

| Row bot | both | both-all | one-blind | mirror-20 | list | pomcp-mixed | Average |
|---|---|---|---|---|---|---|---|
| `pomcp-list-both-all` | 0.585 | — | 0.600 | 0.680 | 0.682 | 0.642 | **0.638 ± 0.015** |
| `pomcp-list-one-blind` | 0.505 | 0.400 | — | 0.590 | 0.618 | 0.595 | 0.541 ± 0.016 |
| `pomcp-list-both` | — | 0.415 | 0.495 | 0.530 | 0.635 | 0.595 | 0.534 ± 0.017 |
| `pomcp-list-mixed` | 0.405 | 0.357 | 0.405 | 0.487 | 0.615 | — | 0.454 ± 0.016 |
| `planner-list-mirror-20` | 0.470 | 0.320 | 0.410 | — | 0.545 | 0.512 | 0.452 ± 0.017 |
| `planner-list` | 0.365 | 0.318 | 0.383 | 0.455 | — | 0.385 | 0.381 ± 0.014 |

Each cell is ± about 0.03. The averages are taken per team pair, so their errors allow for the
pairs being shared. Against the held-out opponents:

| Bot | vs `learned-player` | vs `style-per-decision` |
|---|---|---|
| `pomcp-list-both` | 0.917 | 0.935 |
| `pomcp-list-both-all` | 0.920 | 0.880 |
| `pomcp-list-one-blind` | 0.940 | 0.917 |
| `planner-list-mirror-20` | 0.905 | 0.940 |

**Which part of your play each search bot covers in its tree**, with everything else the same:

| Bot | Its tree over your play covers | Average |
|---|---|---|
| `pomcp-list-one-blind` | nothing (your play is the 20% mirror's) | 0.541 |
| `pomcp-list-both` | your charged moves and shields | 0.534 |
| `pomcp-list-both-all` | those, plus your switches (free ones included), waits to catch, and picks after a faint | 0.638 |

- **Your charged moves:** searching them adds nothing. Head to head, `pomcp-list-both` and the same
  bot without that tree are even (0.495 ± 0.036). Against the other four it averages −0.007 ± 0.025.
  The earlier 0.573 head to head doesn't hold up under the final rules.
- **Your switches and picks:** searching them makes the strongest bot. `-all` beats every other bot
  head to head, 0.585 to 0.682.
  - Replaying the games shows it's mostly switches `-all` doesn't make, above all switching its
    lead (next section).
- **The other rule change:** dropping the free switch after a faint, on the same pairs, moved
  `-all`'s average by +0.034 ± 0.020 and `planner-list`'s by −0.045 ± 0.017. The others moved by
  less than one standard error. Every bot did 0.01 to 0.06 worse against `learned-player` than
  before.

## Why searching your switches wins

`python3 -m experiments.divergence` replays the final round robin's games of `pomcp-list-both` and
`pomcp-list-both-all` against the same four opponents, recording every decision, and
`python3 -m experiments.divergence report` reports them. All 1,600 replays reproduce their saved
results.

Against each opponent, the two bots sit in the same seat, on the same team pairs, with the same
seeds. So the two games on a pair are the same game until the first decision where the two bots
choose differently: until then the opponent sees the same thing, so it chooses the same. Grouping
the 800 pairs of games by that first different decision splits the score difference exactly.
`-all` scores 0.651 against the four, `pomcp-list-both` 0.564:

| First different decision | Games | Change in those games | Share of the +0.087 |
|---|---|---|---|
| only `pomcp-list-both` makes a paid switch | 256 | +0.158 ± 0.041 | +0.051 |
| whether and which charged move to throw | 211 | +0.085 ± 0.042 | +0.022 |
| the free switch in the pause | 56 | +0.107 ± 0.066 | +0.007 |
| shields | 72 | +0.042 ± 0.069 | +0.004 |
| only `-all` makes a paid switch | 125 | +0.020 ± 0.057 | +0.003 |
| waits, other switch targets, picks, never differ | 80 | 0 | 0 |

- **It's mostly the lead.** In 203 of the 256 games where only `pomcp-list-both` switched, it
  switched out its lead on turn 0 to 2, and `-all` kept its lead in.
- **The opponent answers that switch.** After it, the opponent switched within two turns in 41%
  of those games; in `-all`'s games, where it stayed in, in 12%.
- **Over a whole game the rates barely differ:** 1.92 paid switches for `-all`, 2.00 for
  `pomcp-list-both`. It's which switches, not how many.

Why they disagree: in `pomcp-list-both`'s simulations your switches come from the 20% mirror's
default, which reconsiders only within two turns of a new matchup, and only out of a clearly bad
one. So a lead switch into a better matchup looks like it keeps that matchup. In `-all`'s, your
reply is searched, and whoever switches second picks the matchup.

This credits each game to its first different decision, including everything that differs after
it, and the searches are stochastic, so some splits are noise (those groups average near zero).
Top players in the Gdańsk stream often switched their lead where the planner would have stayed
in, so whether `-all` is right to stay in against people is still open.

## Playing against the planner

`python3 -m experiments.play` is a 3v3 battle in the terminal: you play one side, and the
planner (or a heuristic style, `--opponent baiter`) plays the other. Teams are labels as in
`top_teams` (`--you M1 --them F3`), and `--lead` picks who you lead with. On each free turn:
- Enter fast moves once, and `a` keeps fast moving until something changes;
- `1` or `2` throws a charged move, `s1` or `s2` switches, and `w` waits;
- with `--hints`, `h` asks the planner what it would do in your place.

When they throw at you, the game says how much the hit would do and asks whether to shield. You
see what the screen would show, plus their energy counted from their moves the way ManGo does.
At the end you get the result and a timeline of the battle.

### In your browser, turn by turn or in real time

`python3 -m experiments.arena` plays the same battles in your browser. It opens a page at
`http://127.0.0.1:8228`, and `--phone` also serves it on your Wi-Fi, so you can play on your phone.

**Turn by turn** (the default), the game waits for your action on every turn you're free: a fast
move, a charged move you can afford, a switch, or waiting a turn. A fast move takes its whole
length, as in the game: pick a 4-turn move and the next 3 turns play out without you, with every
button locked, unless a charged move interrupts it. Locked turns play out on their own, slower if
you like, or one at a time with Enter. Shield prompts and picks after a faint wait for you. A strip
at the top of the field shows the last two dozen turns: both sides' fast moves from start to the
turn they register, charged moves, shields, switches and faints, and any fast move still going.

**In real time**, the battle runs in this engine at the game's pace:
- a turn every half second, and a pause after each charged move;
- a shield prompt that waits for your answer, as it does turn by turn;
- a pick after a faint, with its own timer.

Fast moves go by themselves: auto attack is always on. A charged move you press goes off when your
fast move finishes.

Either way, every charged move (yours or theirs, shielded or not) is followed by a pause where
either of you can switch for free. Turn by turn, the pause asks you: a bench Pokémon, or **Stay
in** (W, or F). In real time, press a switch during the charged move's pause. Any other switch
costs a turn. When a Pokémon faints, the line says what knocked it out (the move, and whose).

The page gets only what your screen would show: their bench stays hidden until it comes in.
Pokémon sprites (Pokémon Showdown's, or PokeAPI's for anything it lacks) load from the web into
your browser; nothing about the battle is sent.

Two options sit on the setup screen:
- **ManGo info** shows, like ManGo's card, their energy counted from their moves, their switch
  timer, and the fast move and two charged moves they're likely running. That's the moves you've
  seen, and PvPoke's moveset for the rest, shown dimmer until seen. For each charged move it says
  READY or how many of their fast moves (and turns) until they can throw it. It also shows the
  damage each of your moves would do.

When they throw, the shield prompt says a charged move is coming and from whom, not which move, as
in the game. You see the move once you've decided. With ManGo info on, the prompt lists the moves
it could be, going by their counted energy, and what each would do to you. The coach's advice
weighs those same moves, never the real one.
- **Coach** shows what the planner would do in your place.

The setup screen also picks:
- **your team:** yours, PvPoke's, one you faced, or **your own**: any three different species
  (not a Pokémon and its shadow or regional form) from the ones in the game data;
- **its moves:** a fast move and one or two charged moves for each Pokémon. They come from the
  moves PvPoke's data says people run, kept at 3% of its battles or more, plus its recommended
  moveset; the server checks them. Your picks are remembered per team and saved with the battle;
- **shadow or not:** a Shadow box on each Pokémon whose other form is in the game data (51 of the
  161 regular species have their shadow there) swaps it for that form: 20% more attack, 17% less
  defense, and the moves that form runs;
- **your lead;**
- **their team:** a random top team, a random one you faced, or a given one;
- **the opponent:** any of the planners or heuristic styles.

The **blind** opponent picks the rollout planner or POMCP at random and names it only at the end.
That's a way to compare them by playing them yourself. Telling a 10-point gap in win rate apart
takes about 100 games against each.

Finished games go to `data/local/arena/games.jsonl`, which is local only. Each game and saved
battle carries the battle rules it was played under (`arena.RULES`). When the rules change, the
arena deletes the ones from earlier rules when it starts, and your record starts over. Each game
also carries the bots' version (`arena.BOTS`): when the bots change enough, bumping it clears your
record against the earlier ones, and the saved battles stay (they hold both sides' decisions, so
they still replay the same). The setup screen shows your record against each bot, every one of
them, played or not, then by team, and your record against the bot you pick under the picker;
`python3 -m experiments.arena --record` prints the same. **Forfeit**
ends a battle as a loss, which counts in your record, and saves it like any other. ✕ leaves without
counting or saving it.

Each finished battle is also saved whole, in `data/local/arena/battles/` (local only): both teams,
the seed, and every decision both sides made, in order. Since the engine is deterministic given
those, `arena.replay` plays the battle again exactly, and a test checks the replay's timeline
matches. That's what lets the bot learn from the games you play against it: see the next
section's `--arena`.

### How you compare: the bot in your seat

Your record against a bot mixes how well you played with how good your matchups were.
`python3 -m experiments.your_seat` takes the matchups out. For each game you played against
`pomcp-list-both-all` (`BOT=` for another), the same bot plays your side against itself 10 times:
your team and lead against the team you faced, from the same battle seed, at the arena's settings.
A bot scores 0.5 against itself only on even matchups, so its score in your seat is par for the
matchups you had.

The first 22 games, by a player rated 2,750 in Go Battle League (Expert), all with PvPoke's team #1
in its listed order, against a different listed team each game, turn by turn, with ManGo info on
and the bot at 48 rollouts:

| | Score |
|---|---|
| The player | 9 / 22 = 0.409 |
| The bot in the player's seat | 9.5 / 22 = 0.432 |
| The player less the bot, paired by matchup | −0.023 ± 0.105 |

- The player does about as well against the bot as the bot does against itself. Twenty-two games
  rule out only a gap of more than about 0.2 either way.
- The matchups were a little against the player: par was 0.43, not 0.5. A few were close to lost
  from the start: from the player's seat the bot won 0.5 of 10 against #16, and 1 against #13 and #35.
- The player's wins came on the better matchups: par was 0.50 on the games they won and 0.38 on
  the ones they lost.
- No sign of the player learning to beat it: 4 wins in the first 11 games, 5 in the last 11.
- The games came about 75 seconds apart, so turn by turn wasn't much slower than the game.
- These games were under the old CMP rule (shadow bonus and buffs counted). It settled 10 same-turn
  throws differently from the real game, every one for the bot (its Shadow Ninetales and Shadow
  Quagsire, and Thievul lowering the player's Attack), 8 of them knocking the player's Pokémon out
  before its own throw went off. The bot in the player's seat lost those ties too, but it knew the
  rule; the player was planning by the real one.

The next 16 games, under the corrected rule (same team, same bot): the player 11 / 16 = 0.688, the
bot in the player's seat 7.65 / 16 = 0.478, a difference of +0.209 ± 0.114. Whether the player
learned the bot or the first games were held down by the rule, 38 games can't tell apart.

The bot's odd choices (ones most fresh copies of it wouldn't make: at most 1 of 8, replaying the
same game) came about as often before the changes as after: 2.5 a game in the first 23 games with
the code of the time, 1.5 a game in 4 later ones. Most are switches, or staying in, at the moments
where a switch had only to beat the default by one standard error of a few dozen rollouts.

### Fewer bad switches, more rollouts

`pomcp-list-both-all` against itself as the arena ran it (48 rollouts, switches at one standard
error), 100 of the round robin's team pairs from both seats:

| Changed | Score | Thinking per decision |
|---|---|---|
| Switches need 2 standard errors (`:z_switch=2`) | 0.578 ± 0.030 | 0.28 s (0.26 s before) |
| 96 rollouts | 0.605 ± 0.033 | 0.52 s |
| Both | 0.613 ± 0.032 | 0.56 s |

The stricter bar costs nothing; 96 rollouts doubles the thinking. The arena offers both:
`pomcp-list-both-all:z_switch=2` in the opponents, and 96 rollouts.

### Against PvPoke's Trainer Battle AI

PvPoke (pvpoke.com/train/) has an AI to battle, open source (MIT). `experiments.vs_pvpoke` runs PvPoke's own
code unchanged, its battle engine and `TrainingAI.js` at its hardest level (Champion), in Node
(`experiments/pvpoke_bridge.js`), and plays our bot against it in PvPoke's engine. The bot sees what a person
sees: PvPoke's events become the events our engine logs, and the numbers come from PvPoke's each turn. Each
pair of teams plays twice, swapped, and CMP ties alternate as on the training page.

PvPoke's AI is hand-written rules over its simulator: at the start, after a switch and after each charged
move it simulates the matchup under four scenarios (both bait, it doesn't bait, neither baits, fast moves
only), turns the results into weights for switching, farming, baiting or default play, and draws one at
random. At Champion it reads your exact energy and both your charged moves.

Against PvPoke's Champion AI, the same 50 pairs of our top teams (seed 1) for the first six rows. A tie
counts half; "pairs" counts pairs one bot won both ways (the teams can't explain those) and splits.

| Our side | Games | Won-lost-tied | Win rate | Pairs won both / lost both / split |
|---|---|---|---|---|
| random | 100 | 10-89-1 | 10% | |
| casual | 100 | 17-83-0 | 17% | |
| shielder | 100 | 26-73-1 | 26% | |
| nuker | 100 | 34-64-2 | 35% | |
| baiter | 100 | 38-62-0 | 38% | |
| pomcp-list-both-all, 48 rollouts (the website's) | 100 | 72-26-2 | 73% ± 4% | 24 / 2 / 24 |
| pomcp-list-both-all:z_switch=2, 96 rollouts (our strongest), our 48 teams | 500 | 380-118-2 | 76.2% ± 1.9% | 142 / 12 / 96 |
| the same, the 36 teams PvPoke's AI picks from in training | 300 | 228-71-1 | 76.2% ± 2.3% | 83 / 4 / 63 |
| the same, all | 800 | 608-189-3 | 76.2% ± 1.4% | 225 / 16 / 159 |

No hand-written style beats PvPoke's AI; the planner wins three games in four, on PvPoke's own teams as
on ours (15 of those 36 aren't on the list our bot expects you to pick from). On the same 100 battles
the strongest settings and the website's do alike (−0.03 ± 0.06): against this opponent more search
adds nothing measurable.

PvPoke's gamemaster rebalanced 8 moves on 2026-12-06, after our data was made (Mud Bomb 65/45 → 75/50,
Rock Slide 75/45 → 70/40, ...). In these games the bot takes PvPoke's numbers for them
(`vs_pvpoke.pvpoke_moves`); the first 800 games, with our old numbers, had 70 charged moves PvPoke refused
(not enough energy by its costs) and came out 74.2% ± 1.4%, the same within noise (+0.019 ± 0.019 on the
same battles). With PvPoke's numbers none were refused, and the mirror matched PvPoke's HP and energy
before syncing on all but 0.4 turns a game (nearly all a fainted Pokémon's energy).

### Two published 3v3 bots, each in its own engine

Two open projects have bots that play a full 3v3 Great League battle. Neither has a license, so nothing of
either is copied here. `experiments.vs_pogo` and `experiments.vs_pogo_sim` each take a clone of one project
and import it from that folder. As against PvPoke, the battle runs in their engine and our bot sees what a
person sees. A mirror of the battle in our engine turns each of their events into the event our engine
would log. After each turn the mirror takes their numbers, so it can't drift. Our bot is the strongest
setting, `pomcp-list-both-all:z_switch=2` with 96 rollouts. Each pair of teams plays twice, swapped. Over
all 800 games:

- before each sync, the mirror's HP and energy matched their engine's on every turn (about 80,000 turns);
- our bot never chose an action their engine refused.

All of these games use the move numbers from before PvPoke's 2026-12-06 rebalance. Both projects' data
predate it (Solaceonx's `main` dates from 2026-10-10), and so does ours. Solaceonx's networks were also
trained on those numbers (2026-10-12).

A third 3v3 AI, [PVPium](https://www.pvpium.com/battle-simulator/)'s "3v3 Pro", also runs in the browser,
but the site's terms reserve its code and prohibit reverse engineering, so it isn't tried here without its
owner's permission.

#### Solaceonx/pokemon_go: a rule-based bot, a trained one and a search

[Solaceonx/pokemon_go](https://github.com/Solaceonx/pokemon_go) is a 3v3 bot in its own Python simulator,
which that project checks against PvPoke's battles hit for hit (its check passes here, 108 of 108). It has
three players:

- **Planner**: hand-written rules for move choice, timing, baiting, shields, switching, farming and
  sacrifices.
- **Learner**: the Planner, overruled by a trained network wherever the network rates another choice
  higher. Their live player uses it inside the Engine and as the Engine's fallback when time runs out.
- **Engine**: a search over imagined battles, using the network and a learned evaluation. It is that
  project's strongest player (65% against the Learner in its notes). Their live player runs it with time
  limits, at 32 imagined battles judged 40 turns ahead (`website,judge=turn,horizon=40`). Here it runs
  with the lighter settings its README gives (4 imagined battles, 20 turns).

To check that the trained models load correctly, we played them against each other in their engine: the
Learner beat the Planner 58% over 300 games, and the Engine beat the Learner 56.5% over 100. Their bots see our active Pokémon's energy
directly, where our bot counts it.

Their engine differs from ours (and from the game) in two rules a player feels:

- **No free switch after a charged move.** Neither side gets one. Our bot can switch only on an ordinary
  turn, which costs the turn. Its search still runs in our engine, which has the pause, so it can plan a
  free switch that never comes.
- **No waiting.** Each turn's action is a fast move, a charged move or a switch, so our bot's wait becomes a
  fast move (24–42 times per 100 games).

The games use two team pools, 50 pairs (100 games) from each:

- **Our teams**: our top teams without a form-changing Pokémon. Their bots were trained and measured
  without Mimikyu, Cramorant, Morpeko and Aegislash, which leaves 23 of our 48 teams.
- **Their teams**: the 81 teams from that project's own team search, with PvPoke's recommended movesets.

| Their bot | Our teams: won-lost-tied | Win rate | Pairs won both / lost both / split | Their teams: won-lost-tied | Win rate | Pairs won both / lost both / split |
|---|---|---|---|---|---|---|
| Planner | 62-38-0 | 62% ± 5% | 19 / 7 / 24 | 60-40-0 | 60% ± 5% | 17 / 7 / 26 |
| Learner | 67-33-0 | 67% ± 5% | 22 / 5 / 23 | 43-57-0 | 43% ± 5% | 9 / 16 / 25 |
| Engine | 61-39-0 | 61% ± 5% | 18 / 7 / 25 | 54-45-1 | 55% ± 5% | 13 / 9 / 28 |

All three bots played the same 100 battles in each pool, so they can be compared battle by battle:

- **On our teams**, our bot beats all three, and no two of their bots differ by more than the noise
  (the largest gap is 6 ± 6.5 points). A sign test on the pairs won both ways against those lost both ways puts each
  lead below p = 0.05. Against the Learner, 300 more games on new pairs of our teams (seeds 2–7) came out
  164-132-4, 55.3% ± 2.6%, lower than the first 100 (67%), which drew lucky pairs. Over all 400 games our
  bot beats it: 231-165-4, 58.2% ± 2.3%, with 60 pairs won both ways against 27 lost both (p = 0.0005).
- **On their teams**, the Learner is the hardest opponent. It does 17 ± 5 points better against our bot than
  the Planner does on the same battles, and 11.5 ± 5.5 better than the Engine. After the first 100 games
  (43%) the gap wasn't yet clear, so we played 300 more on new pairs of their teams (seeds 2–7). Those
  came out 134-166, 44.7% ± 2.6%, the same as the first 100. Over all 400 games the Learner beats our
  bot: 177-223-0, 44.2% ± 2.3%, with 33 pairs won both ways against 56 lost both (sign test p = 0.019).
  Those teams come from that project's own team search, and its notes measure its bots on them. We
  haven't checked why the Learner is stronger there than on our teams (58.2% for our bot over 400 games).

**Where the Learner gains.** We replayed 8 of the battles our bot won against the Planner but lost to the
Learner (the same seeds reproduce them exactly). In each, we found the Learner's first choice that differs
from the Planner's:

- **A switch** (3 battles): out of a losing matchup on an ordinary turn, to keep a Pokémon and its energy
  for later.
- **Its own shield** (3 battles): saving one the Planner would have used, or using one the Planner
  wouldn't.
- **Throw timing** (2 battles): an expensive move thrown early instead of a bait. Our bot shielded
  neither. The larger was Tinkaton's Gigaton Hammer, thrown with two shields up on each side: it took 93
  of Hippowdon's 121 HP, where the Planner's bait in the same spot did 48.

In these 8 battles the Learner's gains are spread over the decisions its network makes (shields, throws,
switches), not one repeated weakness of our bot.

**With their rules in our bot's search.** Their engine has no free switch after a charged move and no
waiting, but our bot's search used our rules. `--their-rules` turns both off in our engine for the run
(`Battle.FREE_SWITCH` and `Battle.WAITING`, on by default), and the same 400 battles were played again,
with the same teams and dice:

| Our bot's search | Won-lost-tied | Win rate | Pairs won both / lost both / split |
|---|---|---|---|
| our rules | 177-223-0 | 44.2% ± 2.3% | 33 / 56 / 111 |
| their rules | 190-209-1 | 47.6% ± 2.5% | 44 / 54 / 102 (p = 0.36) |

Battle by battle, planning with their rules is +3.4 ± 2.9 points: 68 battles turned into wins and 55 into
losses. The rule mismatch may explain part of the gap, but that change is within noise, and so is the
Learner's remaining lead.

Two other explanations for the split between the pools are untested:

- **The Learner's training.** Its notes suggest that a large share of its training battles were on that
  project's own teams.
- **Our bot's team list.** Every opponent team in our pool is on the 48-team PvPoke list our bot expects
  people to pick from (15% of its prior), and none of their 81 teams is. On our teams it partly knows
  what's coming.

**At 48 rollouts.** The same 800 battles again, with the same teams and dice, but our bot doing 48
rollouts a decision instead of 96. That's half the thinking time: on the M4, a median of 0.10 s a decision
instead of 0.21 s.

| Pool, rules in our search | 96 rollouts | 48 rollouts | Change, battle by battle |
|---|---|---|---|
| PvPoke's top teams, ours | 231-165-4, 58.2% ± 2.3% | 190-208-2, 47.8% ± 2.3% | −10.5 ± 3.0 points |
| Their list, theirs | 190-209-1, 47.6% ± 2.5% | 183-215-2, 46.0% ± 2.4% | −1.6 ± 3.1 points |

At 48, the pairs won both, lost both and split were 36 / 45 / 119 on PvPoke's teams and 38 / 53 / 109
on theirs. On PvPoke's teams, half the rollouts loses the lead over the Learner: 91 battles turned into
losses and 47 into wins. On their teams the change is within noise.

**Latency, theirs and ours.** Their live player runs the Engine at `website,judge=turn,horizon=40`: 32
imagined battles, each judged at the same turn 40 turns ahead, with the Learner inside it and as its
fallback when time runs out. That Engine and our bot at 96 rollouts were timed on the M4, one battle each
in turn (four rounds), so both ran under the same conditions; the battery was at 4 to 5% and Low Power
Mode was on for at least part of the run. Their battles were against their Planner in their engine, ours
against our bot in ours. Only actions count here: the battle stops for a shield or a pick, so those
needn't fit in a turn. An action that took more than 5 ms counts as searched.

| Actions | Their live Engine | Our bot (96 rollouts) |
|---|---|---|
| Searched | 91 of 252 (36%) | 255 of 255 (100%) |
| Per search: median, 90th, 99th percentile | 104, 297, 463 ms | 450, 1,171, 1,945 ms |
| Longest | 463 ms | 2,718 ms |
| Over half a second | none | 118 (46%) |
| Mean over all actions | 48 ms | 588 ms |

A search of ours takes about four times as long as theirs at the median, and ours searches every free
turn, where theirs answers about two actions in three from the network alone. Our bot's candidates on a
plain turn always include farming down and waiting (and switching when one is allowed), so it never has a
single candidate. Their own notes give 390 ms median for 32 battles at 40 turns, but judged the old way
(after 40 steps of each look); judging at the same turn stops looks sooner, which they also found cheaper.
At 20 turns judged the old way, timed the same way earlier, their searches took 227 ms at the median.
Their Engine searched no shields (its default heads leave shields to the Learner); ours searched all 13,
at 318 ms median. Our median here is about twice our earlier idle measurement (207 ms), so absolute times
are inflated; the comparison holds because the two alternated.

**`pomcp-rt` against their live Engine.** The same alternation, now with `pomcp-rt` at 96 rollouts in our
engine with the arena's pacing (against our regular bot), and Low Power Mode off. Time once asked, over
every action:

| Actions, time once asked | Their live Engine | `pomcp-rt` |
|---|---|---|
| Median | 0.0 ms (it searched 91 of 252 actions, 55 ms median each) | 0.1 ms |
| 90th, 99th percentile | 104, 203 ms | 46, 98 ms |
| Longest | 271 ms | 100 ms (`react`) |
| Mean | 26 ms | 9 ms |

`pomcp-rt` had searched all 263 of its searched actions before it was asked, 94% of them with all 96 rounds
(94.4 on average). Its shields, searched in full, took 174 ms at the median and 349 ms at the most. Their
Engine was called directly, without their real-time layer, which also searches during its own fast move,
so their time once asked live may be lower than here. With Low Power Mode off, their searches took about
half as long as in the run above (55 ms median against 104).

**Strength against their live Engine, in real time and not.** Their engine ran the Engine at the live
setting (`--opponent engine-live`: 32 imagined battles judged at the same turn 40 turns ahead), with no
time limit of its own. The battles were the 200 of the Engine row above (seed 1, both pools, the same
teams and dice). Each was played twice:

- `pomcp-rt` at 96 rollouts with the arena's pacing (`--paced`), four battles at a time;
- the regular bot at 96 rollouts, untimed.

`--paced` gives `pomcp-rt` the arena's waits as thinking time: a 3-second countdown, then before each turn
half a second, plus 1.5 s after a charged move and 1 s after a faint. Their rules have no pause.

| Our bot | Our teams: won-lost-tied | Win rate | Pairs won both / lost both / split | Their teams: won-lost-tied | Win rate | Pairs won both / lost both / split |
|---|---|---|---|---|---|---|
| Regular, untimed | 52-48-0 | 52% ± 5% | 13 / 11 / 26 | 45-54-1 | 45.5% ± 5% | 13 / 17 / 20 |
| `pomcp-rt`, paced | 59-40-1 | 59.5% ± 5% | 18 / 9 / 23 | 47-53-0 | 47% ± 5% | 12 / 15 / 23 |

Battle by battle, `pomcp-rt` is +7.5 ± 6.3 points on our teams and +1.5 ± 5.2 on theirs, +4.5 ± 4.1 over
all 200. That is within noise: real time cost it nothing measurable. It searched all 11,730 of its actions
before it was asked, 95.5% with all 96 rounds. A typical battle's slowest answer once asked was 89 ms, and
one action in 200 battles took more than 150 ms (0.61 s).

The live setting is stronger than the README's light one. On the same 200 battles the regular bot did 9.0
± 4.3 points worse against it (−9.0 ± 6.0 on our teams, −9.0 ± 6.3 on theirs).

**On PvPoke's new moves.** Their data (PvPoke's game master of 2026-10-04, still the one in their latest
commit of 2026-12-09) predates the 2026-12-06 rebalance, and so did ours until 2026-12-10. With our new
data, `--our-moves` gives their engine our numbers for the 8 moves that changed, in memory, so both engines
play the current game. Their networks stay as trained, on the old numbers, as their live player's do. About
half of the 200 battles have one of those moves on a team (24 of 50 pairs on our teams, 26 of 50 on theirs).
`pomcp-rt`, paced as before, played the same 200 battles:

| Moves | Our teams | Their teams | Both |
|---|---|---|---|
| before the rebalance | 59-40-1, 59.5% ± 4.9% | 47-53-0, 47.0% ± 5.0% | 53.2% |
| after (`--our-moves`) | 55-45-0, 55.0% ± 5.0% | 50-50-0, 50.0% ± 5.0% | 52.5% |

Battle by battle that's −4.5 ± 6.5 points on our teams, +3.0 ± 5.9 on theirs and −0.8 ± 4.4 over all 200:
no measurable change. The mirror matched their engine on every turn (no turn off before syncing, no action
refused). `pomcp-rt` again had searched every action (11,721) before it was asked, 94.2% with all 96
rounds, and a typical battle's slowest answer took 94 ms (101 ms at the most).

#### yangxinruo/pogo_battle_sim: a hand-written 3v3 policy

[yangxinruo/pogo_battle_sim](https://github.com/yangxinruo/pogo_battle_sim) is a simulator that follows
PvPoke's Battle.js step by step. It has the turn structure of PvPoke's training mode:

- the empty turn after a charged move, where either side can switch for free (our pause);
- a replacement turn after a faint;
- waiting.

Its 3v3 player, `TeamPolicy`, is hand-written:

- **Moves**: bait with the cheaper move while the opponent has a shield.
- **Replacement**: the bench Pokémon with the best matchup score against your active one (0–1000, by
  simulating the 1v1).
- **Switching**: when its matchup scores below 450 and a bench Pokémon scores at least 500 and 100 more,
  unless it is at 25% HP or less.
- **Shields**: simple rules, except no shield in a matchup it loses anyway while it has a bench.

Like PvPoke's AI it sees everything: both teams, bench included, with HP and energy. Its engine has one rule
(PvPoke's) that ours doesn't: during the other side's replacement turn, the surviving side may switch for
free. Our bot never does. The teams are our top teams without a form-changing Pokémon (that engine has
none), 23 of our 48.

| Seed | Games | Won-lost-tied | Win rate | Pairs won both / lost both / split |
|---|---|---|---|---|
| 1 | 100 | 88-12-0 | 88% ± 3% | |
| 2 | 100 | 85-15-0 | 85% ± 4% | |
| both | 200 | 173-27-0 | 86.5% ± 2.3% | 74 / 1 / 25 |

Our bot was offered the free switch 910 times (0–10 a game) and took it 137 times. It lost both games of a
pair once in 100 pairs. This is a different engine and fewer teams than the PvPoke games, so the 86.5% here
and the 76% there can't be compared directly.

### Real time without cutting rollouts

In the arena's real time, the bot with a time limit (`ms=500`) starts thinking only once its turn comes.
The arena waits out the turn first and then asks, so the bot's thinking is added on top of every turn
it decides. `pomcp-rt` (`mango_pomdp/realtime.py`) is the same bot and the same search, arranged to think
while the battle waits instead. During the wait before each turn it searches the decision it's about to
face:

- its action this turn, when it's free;
- in the pause after a charged move, switch or stay, then its action after the pause;
- during its own fast move, its action when the move ends. That position is predicted by playing the
  opponent on fast moves from the belief's likeliest guess, and searched on a copy of the belief that has
  seen those fast moves.

Each decision's rounds are kept, keyed by everything on screen plus the counted energy, until the cap
(`rollouts`). When it's asked, it answers from them if the screen matches, adding at most `react` seconds
(100 ms). Shields and picks after a faint, which the battle stops for, get all their rounds. The README
describes the method for anyone who wants to build it.

`experiments.real_time` plays bot against bot with the arena's pacing and times every answer. It ran 16
battles of `pomcp-rt` against the regular bot, both at 96 rollouts (8 pairs of PvPoke's top teams, seed
11, sides swapped). The runs went four at a time on the M4, which made each decision two to four times
slower than on an idle machine.

| | `pomcp-rt` | The regular bot, thinking when asked |
|---|---|---|
| Actions searched before they were asked | 861 of 861 | none |
| Actions with all 96 rounds | 662 (77%), 89 rounds on average | all |
| Time to answer once asked, median per battle | 0.2 to 1.0 ms | 0.50 to 0.86 s |
| Longest answer | 0.25 s | 3.0 s |
| Shields and picks, longest | 0.48 s (then cut at half a second; now searched in full) | 0.86 s |

The record was 8-8, too few battles to say anything about strength. With fewer than 96 rounds it plays on
what it has, so on a slower computer it plays a little weaker rather than holding up the battle. In two
live arena games against scripted presses, at 24 rollouts while the CPU was busy with other runs, the
median gap between turns was 0.512 s with `pomcp-rt` and 0.591 s with the time-limited bot (90th
percentile 0.591 s against 0.975 s). The turn is 0.5 s.

### On a website, with no server

`python3 -m experiments.build_web` builds the arena as a static site in `web/dist` (git-ignored),
for any static host (GitHub Pages, Netlify and the like): the same page, with only
`pomcp-list-both-all` as the opponent. The bot runs in the visitor's browser: Python in WebAssembly
(Pyodide 0.29.5, loaded from jsDelivr, about 12 MB on the first visit), in a Web Worker so the page
stays responsive while it thinks. Nothing about a battle leaves the browser, and the record is kept in
the browser's storage. The data has only PvPoke's top teams, none of your recorded ones.

- **No threads in a browser.** The server's game waits for your press in its own thread; the engine
  asks for your shield or pick in the middle of a turn. `experiments.arena_web` plays each turn on a
  copy of the battle instead: when it needs a choice you haven't made, it drops the copy and plays the
  turn again from the start once you answer, giving the bot's choices again rather than recomputing
  them. A test checks that the battles it plays match the same answers played straight through.
- **Thinking time** in the browser, per bot decision: about 0.3 s at 12 rollouts and 0.8 s at 48
  (Pyodide in Node on this Mac), roughly twice the server's.

To try it locally: `python3 -m http.server -d web/dist 8229`, then open `http://127.0.0.1:8229`.

It is online at https://jovenstriker.github.io/ManGo/ (GitHub Pages, from the `gh-pages` branch).
`python3 -m experiments.build_web --publish` builds it and pushes the build to that branch, made from
`web/dist` alone so the branch checked out here is untouched; the page updates a minute or so later.

## The opponent's HP as a bar, their stats unknown

Every other result here gives the bot the opponent's exact HP, and gives every Pokémon PvPoke's default
stats, the ones the bot's simulator uses. In the game you see the opponent's HP only as a bar, and their
Pokémon have IVs of their own. `experiments.unknown_hp` takes both away from the bot:

- **The opponent's stats.** Their Pokémon get stats of their own, as IVs under the CP cap would give:
  attack within ±5% of the data's, and defense and HP split at random within ±3%, keeping attack ×
  √(defense × HP), which the CP cap holds fixed. Nobody tells the bot.
- **The bar.** `screen.HPBar` shows the bot the opponent's HP as a bar of 50 steps (2% of their max HP
  each), turned into HP on the default stats (the middle of the step shown; a full bar is full HP). The
  hits the bot sees on the opponent show the bar too.

The bot plays side 0 in three versions, each on the same battles (teams, dice and the opponent's stats):

- **exact**: the bot as before, with their exact HP, planning on the default stats.
- **bar**: their HP only as the bar. Nothing else changes.
- **blur**: the bar, and each round of the search draws their HP from within the step shown, and their
  attack and defense from within ±5% of the default (settings `bar=50,spread=0.05`). Holding a
  knockout for extra farm assumes the worst draw: the top of the step, attack and defense both +5%.

The opponent is the regular bot. It sees what a View shows, which includes the bot's exact HP and its own
stats. All three versions played the same 100 pairs of PvPoke's top Mega Great League teams (seed 1), from
both sides, at 96 rollouts, on PvPoke's data of 2026-12-09.

| Version | Won-lost-tied | Win rate |
|---|---|---|
| exact | 94-106-0 | 47.0% ± 3.5% |
| bar | 85-112-3 | 43.3% ± 3.5% |
| blur | 95-101-4 | 48.5% ± 3.5% |

Battle by battle, averaged per team pair, in win-rate points:

| | Difference | Battles that came out differently |
|---|---|---|
| bar less exact (what the bar costs) | −3.8 ± 4.2 | 76 of 200: 34 better, 42 worse |
| blur less bar (what the draws win back) | +5.3 ± 4.1 | 87: 49 better, 38 worse |
| blur less exact | +1.5 ± 4.0 | 77: 40 better, 37 worse |

- **The bar costs little, and the draws win it back.** Neither difference is beyond the noise. The bar
  alone costs about 4 points, and 200 battles rule out a cost of more than about 12. With the draws, the
  bot does as well as with the exact HP; a loss of more than about 6.5 points is ruled out.
- **All three are below 50%** because the opponent knows more: our exact HP and its own stats. The
  exact version is 3 ± 3.5 points below even.
- **Time.** A battle took a median 76 seconds with exact and with bar, and 81 with blur (both bots'
  thinking, nine battles at once on the M4).

The bar and spread settings are off unless named, since in our arena and on the website both sides use
the default stats and the bot reads the exact HP. A bot that sees only a bar should run with both. The
50-step bar stands in for what a person reads off the screen, and a real opponent's IVs can put their
attack further from the default than 5%.

## Thinking ahead on the phone trial

On 2026-12-09, `pomcp-rt` played 23 ranked Mega Great League battles on a phone, through Solaceonx/pokemon_go's
live player and its bridge to our bot (`scripts/live/mango_engine.py`, branch mango-phone-integration),
and won 13. The bridge's settings differ from ours: 48 particles (ours 200), tree depth 4 (ours 8),
switches weighed only at a new matchup or in a pause (`switch_at="zero-turn"`), an unstructured team
prior, and 125 ms for an action once asked. Its log shows the bot almost never thought ahead (`ponder`,
searching during the waits). The bridge pondered only near a charged move, and the screen it keyed the
saved search by changed with every frame, so 697 of 707 actions were searched from nothing, a median 54
of 96 rounds.

`experiments.ponder_ablation` asks whether that cost it battles. It plays the trial's team
(Clodsire, Rillaboom, Clefable) with the bridge's settings, in our own code, in three versions on the same
battles (team and seed):

- **live**: 125 ms once asked, no thinking ahead, as it ran on the phone.
- **ponder**: the same, thinking through every wait of the arena's real time
  (`experiments.real_time.play_paced`).
- **full**: no clock, every decision gets all 96 rounds.

The bridge's own changes to the bot's choices (its switch bar, its model of the opponent's throws, its
energy draws) are not in it. The opponent is the regular bot (`pomcp-list-both-all:z_switch=2`) at 96
rollouts, untimed, with each of PvPoke's 48 top Mega Great League teams, 6 seeds each, on PvPoke's data
of 2026-12-09.

| Version | Won-lost-tied | Win rate | Actions with all 96 rounds | Median rounds per action |
|---|---|---|---|---|
| live | 129-159-0 | 44.8% ± 5.7% | 11% | 36 |
| ponder | 136-150-2 | 47.2% ± 5.8% | 98% | 96 |
| full | 129-158-1 | 44.8% ± 5.7% | 100% | 96 |

Battle by battle, in win-rate points (288 battles):

| | Difference | Battles that came out differently |
|---|---|---|
| ponder less live | +2.4 ± 7.4 | 117: 62 better, 55 worse |
| full less live | +0.0 ± 7.5 | 122: 61 better, 61 worse |
| full less ponder | −2.4 ± 5.7 | 71: 32 better, 39 worse |

- **Thinking ahead isn't what the bot lacked.** With every wait used, 100% of its actions had their
  search ready when asked, and the win rate moved by +2.4 points, within the noise. With no clock at all
  it moved by 0. 288 battles rule out a gain of more than about 10 points from either.
- **The search is noisy, not short.** Two versions on the same seed came out differently in 71 to 122 of
  288 battles, whichever had more rounds. At these settings 36 rounds play about as well as 96.
- **What this leaves.** The trial's other problems (taps the live player held or refused, losing track of
  the active Pokémon after a faint, switches on turn 1) and the bridge's own changes to the bot are not
  tested here, and the trial's opponents were people, not the regular bot.

## Layout

    data/great_league.json     PvPoke's top 200 Great League Pokémon (stats, types, move usage, counters) and their moves,
                               plus three seen on the Gdańsk stream (Poliwrath, Ursaluna, Lokix)
    data/mega_great_league.json          the same for Mega Great League, plus its top teams, decoded
    data/*_2026_11.json        both, as they were before PvPoke's data of 2026-12-09 (for earlier results)
    data/mega_great_league_top_teams.csv PvPoke's top Mega Great League teams export
    data/mega_great_league_faced_teams.csv  your teams and the full teams you faced (species, lead first)
    data/mega_great_league_my_battles.csv   each of your battles: your team and theirs (species, lead first)
    data/openings_25.json      the opening book for team #25, Cramorant leading (top_teams book 25 --lead 2)
    results/mega_team25.txt    team #25's full results and per-opponent game plans
    results/my_battles.txt     your battles, replayed with the planner (experiments/my_battles.py)
    results/rank_all.txt       every team (PvPoke's, yours, the ones you faced) against every other
    scripts/update_data.sh     re-download and trim PvPoke's data (scripts/trim_data.py)
    scripts/stream_fixtures.py a tournament stream's per-phone ManGo reads, gathered for battle-turns
    mango_pomdp/gamedata.py    types, moves, damage formula
    mango_pomdp/battle.py      the simulator and the player's View
    mango_pomdp/duel.py        the exact endgame solver (one Pokémon left on each side), and the player of its solution
    mango_pomdp/duel.c         the same solver in C
    mango_pomdp/timeline.py    a battle drawn as text, like PvPoke's timeline
    mango_pomdp/team_prior.py  the structured team and moveset prior, and the prior over a list of teams
    mango_pomdp/policies.py    opponent styles, matchup heuristics, baselines
    mango_pomdp/belief.py      energy counting and the particle belief (plus the Oracle)
    mango_pomdp/planner.py     the rollout planner
    mango_pomdp/pomcp.py       the rollout planner with a search tree over your later decisions (POMCP)
    mango_pomdp/realtime.py    pomcp-rt: the POMCP bot thinking while a real-time battle waits
    mango_pomdp/screen.py      the opponent's HP as a bar (HPBar, BarView), for a bot that doesn't read exact HP
    mango_pomdp/match.py       building players by name, playing one battle
    mango_pomdp/battle_turns.py  your recorded battles (local Battle Turns): rebuilt HP, opponent decisions in context
    mango_pomdp/opponent_model.py  how your opponents shield, throw, switch and pick, learned from Battle Turns
    experiments/               tournament.py (3v3 win rates), demo.py (one narrated 3v3 battle),
                               top_teams.py (pick one of PvPoke's top teams and plan against the rest),
                               my_battles.py (your own battles, replayed with the planner),
                               recorded_battles.py, recorded_paths.py (the same from Battle Turns, local),
                               regret.py (your decisions scored, local), play.py (you against the planner),
                               arena.py and arena.html (the same in your browser, turn by turn or in real time),
                               your_seat.py (the bot in your seat on the matchups you played it, local),
                               opponent_model.py (fit and check the opponent model, local),
                               top_players.py (top players' regret next to yours; your opponent model on them;
                               planners compared against real results, local),
                               head_to_head.py (one player against another on listed Mega Great League teams),
                               round_robin.py, held_out.py (bots compared on shared team pairs, with
                               thinking time), round_robin_report.py, free_switch_report.py and
                               compute_tree_report.py, blind_report.py, final_report.py (their reports;
                               results in data/local/results/), divergence.py (the final games replayed,
                               split by where two bots' games first differ),
                               vs_pvpoke.py with pvpoke_bridge.js (the bot against PvPoke's Trainer Battle AI,
                               in PvPoke's engine), vs_pogo.py (Solaceonx/pokemon_go's three 3v3 bots, in its engine),
                               vs_pogo_sim.py (yangxinruo/pogo_battle_sim's TeamPolicy, in its engine),
                               real_time.py (bot against bot with the arena's real-time pacing),
                               unknown_hp.py (the bot with the opponent's HP as a bar and their stats unknown),
                               ponder_ablation.py (thinking ahead on the phone trial's settings)
    tests/                     simulator, solver, prior, belief and planner checks

## Simplifications and next steps

- **Mechanics.** No Charged Attack minigame (every charged move hits at full power) and no
  mega moves (the "+" moves; no listed team runs one). Only the planner waits; the heuristic
  styles always act when free.
  The 3v3 simulator has PvPoke's form changes for Mimikyu, Cramorant and Morpeko, but not
  Aegislash or Minior, and the endgame solver has none (the planner plays those endgames).
  Everyone uses PvPoke's default CP 1500 IVs, except in `experiments.unknown_hp` (The opponent's HP as
  a bar, their stats unknown). The endgame solver ignores the 4-minute clock.
- **Opponents.** In the Great League tournament, opponents are the four heuristic styles, so
  "hard to exploit" is only tested against them: the lowest per-style win rate is a crude
  exploitability number. The Mega Great League experiment also plays the planner against
  itself. A best-response search against it is the next step.
- **Planner.** The rollout planner decides one action at a time with fixed rollout policies,
  and its catches rely on the opponent throwing when its style model says it will. POMCP looks
  further ahead over your own decisions, and beats it head to head. But both still play the
  opponent by a style or the learned model, so neither plans for an opponent who adapts to
  them. POMCP isn't the default yet. Its depth, prior, exploration and fpu have been swept
  one at a time, but its observation keys haven't been tuned. At 12 rounds its tree only
  reaches about 4 decisions deep.
- **Real battles.** The learned opponent model comes from about 60 battles, so more recordings
  would tighten it most. The planner's win estimates are overconfident against real results,
  which makes regret only a rough measure. Two things could fix that: a value estimate learned
  from real results, and rollouts that play your own side less deterministically.
