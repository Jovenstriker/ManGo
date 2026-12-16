# ManGo POMDP: a planning bot for Pokémon GO trainer battles

A bot for 3v3 Great League trainer battles in Pokémon GO. It treats the battle as a POMDP (a partially
observable Markov decision process): it never sees your energy, your bench or the moves you haven't used
yet. So it keeps a belief about them and plans with Monte Carlo tree search over that belief.

The bot is `pomcp-list-both-all:z_switch=2`, run at **96 rollouts** per decision. Every command below uses
96.

**In real time, use `pomcp-rt`** (`pomcp-rt:rollouts=96`). It's the same bot with the same 96 rollouts,
but it thinks while the battle waits, so once asked it answers in about a millisecond. The regular bot only
starts thinking when asked. In real time it either holds up the turn for its search (0.2 s typically, up to
0.9 s at 96 rollouts) or, given a time limit, cuts the search short. Your code has to call `pomcp-rt`'s
`ponder` during the wait before each turn; see Real time without cutting rollouts.

It began as the AA228/CS238 project *ManGo: Gotta Predict 'Em All*, and it's separate from the
[ManGo app](https://github.com/Jovenstriker/ManGo). To try it without installing anything, play it at
https://jovenstriker.github.io/ManGo/.

## Set up

You need Python 3.10 or later, and nothing else: there are no packages to install. On a Mac, `python3`
may be the system's 3.9. Check with `python3 --version`, and if needed get a newer one from python.org or
Homebrew.

A C compiler is optional, and the main bot doesn't use one. It only speeds up the exact endgame solver of
the `planner-list-mirror` bots, which otherwise falls back to slower Python. On a Mac, get one with
`xcode-select --install`.

    git clone https://github.com/Jovenstriker/mango-pomdp
    cd mango-pomdp

**In VS Code:**

1. Open the `mango-pomdp` folder (File > Open Folder).
2. Install the Python extension if VS Code asks.
3. Pick a Python 3.10+ interpreter (Command Palette > "Python: Select Interpreter").

The Run and Debug panel then has ready-made launch configurations (in `.vscode/launch.json`), all at 96
rollouts:

- **Watch the bot play a battle**
- **Play against the bot in your browser**
- **Your bot against ours: win rate** and **Your bot against ours: watch a battle**
- **Bot against bot**
- **Run the tests**

Pick one and press F5. You can also open `run_bot.py` and press the ▶ Run button.

**In any other editor or a terminal,** run the commands below from the `mango-pomdp` folder.

## Rollouts

`rollouts` is how hard the bot thinks: the number of rounds it plays for each decision.

**A round** draws one guess at the opponent's team from the bot's belief. Then it plays every candidate
action once from that guess to the end of the battle, all with the same random seed. So at 96 rollouts, a
decision with four candidates is 96 rounds of 4, or 384 simulated battles.

**Choosing.** The bot compares each candidate with its default choice over the paired results of all the
rounds. It leaves the default only when the average gain is more than `z` standard errors: 1 for most
options, 2 for a switch (`z_switch=2`), and 3 for a switch or a wait at an unusual moment. Giving every
candidate the same guess and seed in a round is what lets the rounds tell close options apart, so keep
that pairing if you write your own version.

**Setting it to 96**, wherever the bot runs:

| Where | How |
|---|---|
| `run_bot.py` | 96 by default; `--rollouts` changes it |
| `head_to_head` and `real_time` | `--rollouts 96` |
| Your own code | `make_player(..., rollouts=96, ...)` |
| The bot's name | `pomcp-list-both-all:z_switch=2,rollouts=96`, which wins over whatever the command passes |
| The arena page | pick 96 rollouts under Opponent thinking (the page starts at 48) |

Fewer rollouts think faster and play weaker. More are allowed on the command line and in code, and each
decision takes longer in proportion: doubling the rollouts roughly doubles the time.

**Latency.** The time per decision for `pomcp-list-both-all:z_switch=2`, measured bot against bot on an
Apple M4 laptop with nothing else running:

| Rollouts | Median | 90th percentile | Longest |
|---|---|---|---|
| 48 | 0.10 s | 0.34 s | 0.56 s |
| 96 | 0.21 s | 0.63 s | 0.90 s |

The slow decisions are free turns with several candidates. At 96, shields took at most 0.21 s and picks
after a faint at most 0.10 s. Anything else running on the computer, another battle included, slows every
decision. To time your own computer, `experiments.real_time` (below) records every answer.

## Watch the bot play

    python3 run_bot.py

It plays one battle between two of PvPoke's top teams. The bot is on one side and a heuristic "baiter"
on the other, and the battle is narrated from the bot's side: each switch, charged move and faint, the
energy it counts for the opponent, and what it believes is on their bench. The options:

    python3 run_bot.py --opponent planner-list            # who it plays (any player name, below)
    python3 run_bot.py --rollouts 48                      # how hard it thinks (default 96)
    python3 run_bot.py --bot-team "#3" --their-team "#10" # PvPoke's top teams by number
    python3 run_bot.py --seed 7                           # the same seed replays the same battle

The team numbers are the rows of `data/mega_great_league_top_teams.csv`.

## Play against it

    python3 -m experiments.arena

This opens http://127.0.0.1:8228 in your browser. On the page:

1. Pick your team, and the opponent: `pomcp-list-both-all:z_switch=2`, or `pomcp-rt` for real time.
2. Pick 96 rollouts under Opponent thinking.
3. Play turn by turn or in real time.

The page shows only what your screen would show in the game: their bench stays hidden until it comes
in. In real time, `pomcp-list-both-all:z_switch=2` thinks once its turn comes, for at most half a second
(one turn), and the battle waits for it. `pomcp-rt` does its thinking while the battle waits anyway, so
it doesn't hold up the turns. Turn by turn, nothing is timed and the two are the same bot. Options:

- `--phone` also serves the page on your Wi-Fi, so you can play from your phone.
- `--port` picks another port.
- `--no-open` doesn't open a browser.

## Real time on your phone

You can play the bot in real time on a phone, Android or iPhone, in two ways.

**Served from your computer (the stronger bot).** Run

    python3 -m experiments.arena --phone

and open the address it prints for your phone, `http://<your computer's address>:8228/`, in the phone's
browser (Chrome on Android). The phone has to be on the same Wi-Fi. If your computer asks whether Python
may accept incoming connections, allow it. The page is on your phone, but the bot thinks on your computer,
at your computer's speed. Anyone on your Wi-Fi can open the page while it runs.

**The website** (https://jovenstriker.github.io/ManGo/, or your own copy). There's nothing to install, but
the bot runs inside the phone's browser, which is much slower than a computer. In the same time it gets
through fewer rounds, so it plays weaker. On a slow enough phone it can't fit two rounds, and then it plays
its default move. A copy built from this code also offers `pomcp-rt`.

**Adjusting it for real time:**

- **Opponent.** Pick `pomcp-rt` with 96 rollouts. It thinks while the battle waits, so the battle keeps its
  pace. It stops a decision early only when the wait runs out first.
- **Coach.** The coach is a second planner, thinking on every turn you're free. It adds its own wait to
  each turn, so turn it off for the smoothest real-time battle.
- **Speed.** Half speed and quarter speed give you more time. The bot's time per decision stays the same.
- **Keep the page in front.** Switching apps or locking the phone pauses a real-time battle. Tap the battle
  to resume.
- **Your own code.** Use `pomcp-rt` and call its `ponder` while you wait (Real time without cutting
  rollouts). If your code can't call it during the wait, add `ms=` to the regular bot's name instead, as in
  `pomcp-list-both-all:z_switch=2,ms=500`. That caps each decision's time by cutting its search short
  (see the settings under How it works).

## Real time without cutting rollouts

In a real-time battle a turn goes by every half second, whether or not the bot has decided. A bot that
starts thinking only when it's asked either holds up the turn or cuts its search short. `pomcp-rt` is
`pomcp-list-both-all:z_switch=2` with the same search and the same 96 rollouts, arranged so the thinking
happens while the battle waits. The reference code is `mango_pomdp/realtime.py`, about 250 lines on top of
the regular bot. Run it as `pomcp-rt:rollouts=96`: 96 is its cap, the most rounds it plays for one
decision.

**Why it answers so fast.** It doesn't search any faster than the regular bot; it searches earlier. Before
each turn the battle waits half a second, and 1.5 to 2 seconds after a charged move or a faint. During the
wait nothing on screen changes, so the bot knows exactly what it will be asked and runs its rounds then. While
its own fast move runs, it can't act, so it predicts the position it will face when the move ends and works
on that over several waits. When the turn comes, its answer is a lookup in a search that's already done.
Only a decision it didn't foresee, say because the opponent threw a charged move, needs new rounds, and
those are capped at 100 ms.

The method, for anyone building it into their own bot:

1. **Search in rounds that can stop anywhere.** After any number of rounds the candidates have been
   compared fairly (Rollouts, above), so the search can stop when time runs out and choose on the rounds
   it has. With fewer than two rounds there's no standard error, so play the default move.
2. **Think before you're asked.** The position you'll decide on is on screen before the turn comes, and
   nothing changes between the start of the wait and your decision. So search during the wait, and answer
   at once when asked.
3. **Think ahead through your own fast move.** A fast move of n turns locks you out for n − 1 turns, which a
   plain bot spends idle. Instead, predict the position when your fast move ends, assuming the opponent
   keeps fast moving. Fast-move damage and energy are fixed numbers, so the prediction is exact whenever
   they do. (If you haven't seen their fast move yet, use your belief's likeliest one.) Search that
   position on a copy of your belief that has seen those fast moves, so their counted energy is right.
   Do the same in the pause after a charged move: search switch or stay, then the action after the pause
   if nobody switches. When nobody switches, that next turn comes with no wait at all.
4. **Keep each decision's rounds, keyed by the whole position.** Key each search by everything on screen
   plus the opponent's counted energy. Add rounds to it across waits until it reaches the cap of 96. When
   you're asked, reuse the search only if the key matches exactly. A wrong prediction (they threw or
   switched) then costs only the time spent on it, never a wrong answer: an action you didn't foresee
   gets a short search from scratch (`react`, 100 ms by default).

Shields and picks after a faint come in the middle of a turn, while the battle stops for them. They
don't have to fit in half a second, so they get all 96 rounds.

In outline:

```python
# While the battle waits before a turn (the host calls this):
def ponder(view, seconds):
    target = view if free_this_turn(view) else predict_my_next_decision(view)   # they keep fast moving
    search = searches.setdefault(key(target), new_search(target))
    add_rounds(search, until=now() + seconds, cap=96)

# When asked for an action:
def act(view):
    search = searches.setdefault(key(view), new_search(view))
    add_rounds(search, until=now() + react, cap=96)
    return choose(search)   # the default, unless another option beats it by z standard errors
```

In `realtime.py`, `RealTime.ponder` is `ponder`, `RealTime.foresee` is `predict_my_next_decision`,
`fork_belief` makes the copy of the belief, and `_screen` is `key`.

**Hooking it up.** Whatever runs the battle calls `bot.ponder(view, seconds)` while it waits before each
turn, and then asks for decisions as usual (`act`, `shield`, `replace`). In the arena that's `Game._wait`;
on the website, `WebGame._ponder`, a slice per tick. To play it against the regular bot with the arena's
pacing, every answer timed:

    python3 -m experiments.real_time --bot pomcp-rt:rollouts=96 --foe "pomcp-list-both-all:z_switch=2" --rollouts 96 --pairs 5

Its decisions depend on the computer's speed, not just the seed.

**Latency in real time.** `pomcp-rt` against the regular bot, both at 96 rollouts, in 16 battles with the
arena's pacing. They ran four at a time on the M4, which made each decision two to four times slower than
on an idle machine:

| | `pomcp-rt` | The regular bot, thinking when asked |
|---|---|---|
| Time to answer an action once asked, median per battle | 0.2 to 1.0 ms | 0.50 to 0.86 s |
| Longest answer to an action | 0.25 s | 3.0 s |
| Actions it had searched before it was asked | all | none |
| Actions with all 96 rounds | 77%, 89 rounds on average | all |

The regular bot's answer time is how long the battle waits for it. With `ms=500` it stops at half a
second and chooses on the rounds it has. `pomcp-rt` searches in the waits instead, so the turns stay on
time; when a wait runs out first, it too chooses on the rounds it has.

On an idle M4, in four battles with the arena's pacing, `pomcp-rt` had all 96 rounds on 94% of its actions
(94.4 on average). Once asked, it answered an action in 0.1 ms at the median, 46 ms at the 90th
percentile and 100 ms at the most (`react`). Its shields, searched in full, took 174 ms at the median and
349 ms at the most.

Against Solaceonx's Engine, run as their live player runs it, `pomcp-rt` played 200 battles with the
arena's pacing, four at a time on the M4 (`experiments/vs_pogo.py --paced`). It had searched all 11,730
of its actions before it was asked, 95.5% of them with all 96 rounds. A typical battle's slowest answer took
89 ms. One action in the 200 battles took more than 150 ms (0.61 s). On the same 200 battles it did as well
as the regular bot thinking untimed (+4.5 ± 4.1 points, within noise), so real time costs it nothing
measurable.

## Test your own bot against it

Write your bot as a Python file in the `mango-pomdp` folder. `example_bot.py` is a simple one to start
from:

    cp example_bot.py my_bot.py

A bot is a class named `Bot`, made as `Bot(seed)`, with three methods:

- `act(view)`: your Pokémon is free to act. Return one of `view.legal_actions()`: `FAST`, `CHARGED(i)`,
  `SWITCH(i)` or `WAIT`, from `mango_pomdp.battle`.
- `shield(view)`: a charged move is coming at you. Return `True` to shield. As in the game, you aren't told
  which move it is.
- `replace(view)`: your Pokémon fainted. Return who comes in next, one of `view.me.bench()`.

Two more are optional: `start(side)`, called before the battle, and `observe(events)`, called after each
turn with what both players saw happen. Use `observe` to count the opponent's energy from their fast moves.

`view` holds only what a player sees on the screen: your own team in full; their active Pokémon, its HP
and buffs, their shields and how many Pokémon they have left. Their energy, their bench and the moves they
haven't used aren't in it. The top of `example_bot.py` lists what's there. (`view._b` is the whole battle,
hidden parts included. A fair bot leaves it alone.)

Then play your bot against ours:

    python3 -m experiments.head_to_head my_bot.py "pomcp-list-both-all:z_switch=2" --pairs 20 --rollouts 96

This plays random pairs of PvPoke's top teams. Each pair is played twice with the teams swapped, so
neither side gains from the stronger team. It prints your bot's win rate (a tie counts half) and its
standard error. More `--pairs` gives a closer estimate, and `--workers` sets how many processes to use.

To watch one battle, narrated from our bot's side:

    python3 run_bot.py --opponent my_bot.py

In VS Code, the two **Your bot against ours** configurations run these with `example_bot.py`. Change the
file name in `.vscode/launch.json` to yours. Breakpoints in your bot work in **watch a battle**.

## Use it in your own code

Put your script in the `mango-pomdp` folder, next to `run_bot.py`, and Python finds the package:

```python
from mango_pomdp import gamedata
from mango_pomdp.match import make_player, play
from mango_pomdp.team_prior import TeamPrior

gd = gamedata.use("mega_great_league")      # PvPoke's Mega Great League data and its top teams
prior = TeamPrior(gd)                        # the bot's prior over the team its opponent might bring
mine, theirs = gd.teams[0], gd.teams[1]      # two of PvPoke's top teams
bot = make_player("pomcp-list-both-all:z_switch=2", gd, prior, seed=1, rollouts=96,
                  teams=[t for t in gd.teams if t is not mine])   # the teams it expects its opponent to pick from
foe = make_player("baiter", gd, prior, seed=2)                     # any player name works here
battle = play(gd, [list(mine.spec), list(theirs.spec)], [bot, foe], seed=3)
print({0: "the bot wins", 1: "the baiter wins", -1: "a tie"}[battle.winner])
```

The other formats are `gamedata.use("great_league")` and `gamedata.use("holiday_cup")` (Holiday Cup: Great
League Edition: Normal, Grass, Electric, Flying, Ice and Ghost types). PvPoke publishes no top teams for Holiday
Cup, so `gd.teams` is empty there: give both sides teams of your own, and the bot `TeamPrior(gd)`.

`make_player` takes:

- **`rollouts`:** how hard it thinks (96; see Rollouts).
- **`teams`:** the list of teams it expects its opponent to pick from.
- **`listed_share`** (optional): the chance it gives the opponent's team being on that list at all.

`make_player` also takes the path to your own bot's file, as in `make_player("my_bot.py", gd, prior, seed=2)`.
**In real time,** make `pomcp-rt` the same way and call its `ponder(view, seconds)` while the battle waits
before each turn. `play_paced` in `experiments/real_time.py` is a complete real-time loop in about 30 lines.
The line that matters is `bot.ponder(View(b, side), wait)` before each `b.step(players)`.

## Bot against bot

The same command puts any two players against each other, and prints the first one's win rate:

    python3 -m experiments.head_to_head "pomcp-list-both-all:z_switch=2" planner-list --pairs 20 --rollouts 96

**Players you can name** here, in `run_bot.py` and in `make_player`, besides your own bot's file:

- `random`;
- the heuristic styles `shielder`, `baiter`, `nuker` and `casual`;
- the rollout planners `planner`, `planner-list` and `planner-list-mirror-20`;
- the POMCP bots `pomcp-list-both` and `pomcp-list-both-all`;
- `pomcp-rt`, the real-time version of `pomcp-list-both-all:z_switch=2`.

Names with `learned` or `mixed` in them need an opponent model fitted on recorded battles, which isn't
included. The full list is `PLAYERS` in `mango_pomdp/match.py`.

## Host your own copy of the website

The website is the same arena, running entirely in the visitor's browser: Python in WebAssembly
(Pyodide), with no server.

    python3 -m experiments.build_web                 # builds the site in web/dist
    python3 -m http.server -d web/dist 8229          # try it at http://127.0.0.1:8229

`web/dist` works on any static host (GitHub Pages, Netlify and the like). To put it on GitHub Pages:

1. Fork this repository, and clone your fork.
2. Run `python3 -m experiments.build_web --publish`. It commits `web/dist` to the `gh-pages` branch of
   your fork and pushes it, without touching the branch you have checked out.
3. On GitHub, open Settings, then Pages, and choose "Deploy from a branch", `gh-pages`, root.

## How it works

**The battle as a POMDP.**

| POMDP piece | Here |
|---|---|
| State | Both teams' HP, energy, buff stages, shields and switch timers, who is mid fast move, and the battle clock. Also the opponent's hidden team and movesets |
| Actions | When your fast move finishes: a fast move, a charged move you can afford, or a switch. When a charged move comes in: shield or not. After a faint: which Pokémon comes in |
| Transitions | `mango_pomdp/battle.py`, in half-second turns, following PvPoke's `Battle.js` |
| Observations | What a player sees: your own team in full; their active Pokémon, its HP and buffs, their shields, how many Pokémon they have left, and every move they've used |
| Reward | +1 for a win, −1 for a loss, 0 for a tie, at the end |

**What it believes.** The bot counts the opponent's energy from the moves it sees, as a player would.
It keeps a set of particles, each a full guess at the opponent's team and movesets. The guesses start
from PvPoke's list of top teams (the `list` in its name) and a general prior over Pokémon and movesets.
They narrow as Pokémon and moves show up.

**How it chooses.** At each decision that matters, it runs POMCP (partially observable Monte Carlo
planning; Silver and Veness, 2010). The decisions that matter are:

- a free turn with a charged move affordable;
- a switch moment;
- the window to catch a throw;
- a shield prompt;
- a pick after a faint.

Between them it uses fast moves. Each round, for each candidate action, it:

1. takes the round's guess from the belief;
2. plays the candidate;
3. follows a search tree over the battle's later decisions;
4. finishes the battle with a fast rollout policy, scoring the result plus a little for the HP left.

**The rest of its name:**

- **`both`:** a second search tree covers the opponent's charged-move decisions in its simulations
  (throw or fast move, which move, shield or not), choosing what is worst for the bot. So it works out
  the opponent's best replies instead of guessing a play style.
- **`all`:** the opponent's switches, waits to catch a throw, and picks after a faint are in that
  search too.
- **`z_switch=2`:** a switch has to beat the default choice by two standard errors, not one, so noisy
  rollouts don't send it into a bad matchup.

**Shields.** Like a person, the bot decides a shield knowing only that a charged move is coming and what
the opponent could afford, never which move it is.

**Settings.** A POMCP bot's settings go after the colon, as in `pomcp-list-both-all:z_switch=2,rollouts=96`:

| Setting | What it does |
|---|---|
| `rollouts` | its rounds per decision, in place of the `rollouts` it was given, so two bots in one match can differ |
| `z_switch` | how many standard errors a switch must win by |
| `ms` | the most milliseconds a decision may take (`pomcp-rt` uses `react` for actions instead) |
| `react` | `pomcp-rt` only: the most milliseconds an action may take once it's asked (default 100) |
| `bar` | the opponent's HP is shown as a bar of this many steps (wrap the bot in `screen.HPBar`): each round draws their HP from within the step shown |
| `spread` | each round draws the opponent's attack and defense from within ± this share of the data's (0.05: 5%), for opponents whose IVs it doesn't know |
| `depth` | how many decisions deep the search tree grows |
| `c` | how much the tree explores |
| `lean` | how strongly the tree starts out favoring the rollout policy's choice |
| `fpu` | the value an untried action starts with |

**Time limits.** With `ms`, each decision searches until it has done its rounds or its time is nearly up,
whichever comes first. If the time allows fewer than two rounds, it plays its default move. So
`pomcp-list-both-all:z_switch=2,rollouts=96,ms=500` plays all 96 rounds when they fit in half a second,
and as many as fit when they don't. How far it gets then depends on the computer's speed, so a seed no
longer replays a battle exactly. The arena's real-time mode sets a 500 ms limit.

## Layout

    run_bot.py                 watch the bot play one battle
    example_bot.py             a simple bot to copy and make your own
    mango_pomdp/battle.py      the battle simulator, and View: what a player sees
    mango_pomdp/gamedata.py    Pokémon, moves, types and the damage formula, from PvPoke's data in data/
    mango_pomdp/team_prior.py  the prior over a team and its movesets, and over PvPoke's list of top teams
    mango_pomdp/belief.py      energy counting and the particle belief
    mango_pomdp/planner.py     the rollout planner that POMCP builds on
    mango_pomdp/pomcp.py       POMCP, and the trees over both sides' decisions
    mango_pomdp/realtime.py    pomcp-rt: the same bot, thinking while a real-time battle waits
    mango_pomdp/policies.py    the heuristic styles and the rollout policy
    mango_pomdp/match.py       players by name (make_player) and one battle (play)
    experiments/arena.py       the arena; arena_web.py and build_web.py make the website
    experiments/head_to_head.py  one player against another
    experiments/real_time.py   bot against bot with the arena's real-time pacing, timing every answer
    tests/                     python3 -m unittest discover tests
    data/                      PvPoke's data and its top teams
    .vscode/launch.json        the VS Code launch configurations
    NOTES.md                   the full lab notes: every experiment and its results, in order

## License

MIT (`LICENSE`). The Pokémon and team data in `data/` comes from [PvPoke](https://github.com/pvpoke/pvpoke),
under its MIT license (`data/PVPOKE_LICENSE`). Pokémon and Pokémon GO are trademarks of Nintendo,
Creatures, GAME FREAK, The Pokémon Company and Niantic. This project isn't affiliated with or endorsed by
any of them.
