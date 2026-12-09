# ManGo POMDP: a planning bot for Pokémon GO trainer battles

A bot for 3v3 Great League trainer battles in Pokémon GO. It treats the battle as a POMDP (a partially
observable Markov decision process): it never sees your energy, your bench or the moves you haven't used
yet. So it keeps a belief about them and plans with Monte Carlo tree search over that belief. The bot is
called `pomcp-list-both-all:z_switch=2`.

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

The Run and Debug panel then has ready-made launch configurations (in `.vscode/launch.json`):

- **Watch the bot play a battle**
- **Play against the bot in your browser**
- **Your bot against ours: win rate** and **Your bot against ours: watch a battle**
- **Bot against bot**
- **Run the tests**

Pick one and press F5. You can also open `run_bot.py` and press the ▶ Run button.

**In any other editor or a terminal,** run the commands below from the `mango-pomdp` folder.

## Watch the bot play

    python3 run_bot.py

It plays one battle between two of PvPoke's top teams. The bot is on one side and a heuristic "baiter"
on the other, and the battle is narrated from the bot's side: each switch, charged move and faint, the
energy it counts for the opponent, and what it believes is on their bench. The options:

    python3 run_bot.py --opponent planner-list            # who it plays (any player name, below)
    python3 run_bot.py --rollouts 96                      # how hard it thinks (default 48; more is stronger and slower)
    python3 run_bot.py --bot-team "#3" --their-team "#10" # PvPoke's top teams by number
    python3 run_bot.py --seed 7                           # the same seed replays the same battle

The team numbers are the rows of `data/mega_great_league_top_teams.csv`.

## Play against it

    python3 -m experiments.arena

This opens http://127.0.0.1:8228 in your browser. On the page:

1. Pick your team, and `pomcp-list-both-all:z_switch=2` as the opponent.
2. Pick how hard it thinks.
3. Play turn by turn or in real time.

The page shows only what your screen would show in the game: their bench stays hidden until it comes
in. In real time, the bot stops searching after half a second, one turn, rather than hold up the battle
longer. Options:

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
the bot runs inside the phone's browser, which is much slower than a computer. In the same half second it
does fewer rollouts, so it plays weaker. On a slow enough phone it can't fit two rounds of rollouts, and then
it plays its default move.

**Adjusting it for real time:**

- **Opponent thinking.** In real time, each decision stops at half a second whatever you pick here, so a
  higher setting only helps where the device can use it: from your computer, pick the highest. The battle
  waits while the bot thinks, though. If it stutters each time the bot decides, as it can on the website on a
  phone, pick a lower setting.
- **Coach.** The coach is a second planner, thinking on every turn you're free. It adds its own wait to
  each turn, so turn it off for the smoothest real-time battle.
- **Speed.** Half speed and quarter speed give you more time. The bot's half second stays the same.
- **Keep the page in front.** Switching apps or locking the phone pauses a real-time battle. Tap the battle
  to resume.
- **Your own code.** Add `ms=` to the bot's name, as in `pomcp-list-both-all:z_switch=2,ms=500`, to give it
  any time limit (see the settings under How it works).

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

    python3 -m experiments.head_to_head my_bot.py "pomcp-list-both-all:z_switch=2" --pairs 20 --rollouts 48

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
bot = make_player("pomcp-list-both-all:z_switch=2", gd, prior, seed=1, rollouts=48,
                  teams=[t for t in gd.teams if t is not mine])   # the teams it expects its opponent to pick from
foe = make_player("baiter", gd, prior, seed=2)                     # any player name works here
battle = play(gd, [list(mine.spec), list(theirs.spec)], [bot, foe], seed=3)
print({0: "the bot wins", 1: "the baiter wins", -1: "a tie"}[battle.winner])
```

`make_player` takes:

- **`rollouts`:** how hard it thinks.
- **`teams`:** the list of teams it expects its opponent to pick from.
- **`listed_share`** (optional): the chance it gives the opponent's team being on that list at all.

`make_player` also takes the path to your own bot's file, as in `make_player("my_bot.py", gd, prior, seed=2)`.

## Bot against bot

The same command puts any two players against each other, and prints the first one's win rate:

    python3 -m experiments.head_to_head "pomcp-list-both-all:z_switch=2" planner-list --pairs 20 --rollouts 48

**Players you can name** here, in `run_bot.py` and in `make_player`, besides your own bot's file:

- `random`;
- the heuristic styles `shielder`, `baiter`, `nuker` and `casual`;
- the rollout planners `planner`, `planner-list` and `planner-list-mirror-20`;
- the POMCP bots `pomcp-list-both` and `pomcp-list-both-all`.

Names with `learned` or `mixed` in them need an opponent model fitted on recorded battles, which isn't
included. The full list is `PLAYERS` in `mango_pomdp/match.py`.

## Run it at 96 rollouts

The experiments in `NOTES.md` ran the bot at 96 rollouts. The examples above use 48, which costs half as
much and plays weaker. To run it as in the experiments, give it 96 wherever it takes `rollouts`:

    python3 run_bot.py --rollouts 96
    python3 -m experiments.head_to_head my_bot.py "pomcp-list-both-all:z_switch=2" --pairs 20 --rollouts 96

- **In your own code:** `make_player("pomcp-list-both-all:z_switch=2", gd, prior, seed=1, rollouts=96, teams=...)`.
- **In the bot's name:** `pomcp-list-both-all:z_switch=2,rollouts=96`. This overrides the `rollouts` the
  command passes, so only this bot gets 96 even when the other player in the match is a POMCP bot too.
- **In the arena:** pick 96 under how hard it thinks.

**What 96 means.** `rollouts` counts rounds. Each round draws one guess at the opponent's team from the
belief, then plays every candidate action once from that guess to the end of the battle, all with the same
random seed. So at 96, a decision with four candidates is 384 simulated battles. The bot then compares
each candidate with its default choice over the 96 paired results. It leaves the default only when the
average gain is more than `z` standard errors: 1 for most options, 2 for a switch with `z_switch=2`, and 3
for a switch or a wait at an unusual moment. If you write your own version, keep the pairing. Giving every
candidate the same guess and seed in a round is what lets 96 rounds tell close options apart.

**What it costs.** On an Apple M4 laptop with nothing else running, a decision at 96 rollouts took
0.21 s at the median, 0.63 s at the 90th percentile and 0.9 s at the most. At 48 it took about half as
long: 0.10, 0.34 and 0.56 s. Shields and picks after a faint were quicker in the same timing, under a quarter second at 96.
Running several battles at once on one computer slows each decision.

**In real time.** The arena's real time gives each decision half a second (see Real time on your phone).
At 96 rollouts most decisions finish in that time; the slowest stop early and choose on the rounds they
finished. For the most out of 96 in real time, serve the arena from a computer rather than use the website
on a phone, and turn the coach off.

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

Between them it uses fast moves. Each simulation:

1. draws one guess from the belief;
2. plays one candidate action;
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

**Settings.** A POMCP bot's settings go after the colon, as in `pomcp-list-both-all:z_switch=2,depth=4`:

| Setting | What it does |
|---|---|
| `depth` | how many decisions deep the search tree grows |
| `c` | how much the tree explores |
| `lean` | how strongly the tree starts out favoring the rollout policy's choice |
| `fpu` | the value an untried action starts with |
| `z_switch` | how many standard errors a switch must win by |
| `ms` | the most milliseconds a decision may take |
| `rollouts` | its rollouts, in place of the `rollouts` it was given, so two bots in one match can differ |

**Real time.** With `ms`, each decision searches until it has done its rollouts or its time is nearly up,
whichever comes first. If the time allows fewer than two rounds of rollouts, it plays its default move.
So `pomcp-list-both-all:z_switch=2,ms=500` with a high `rollouts` thinks as hard as half a second allows.
How far it gets then depends on the computer's speed, so a seed no longer replays a battle exactly. The
arena's real-time mode sets a 500 ms limit.

## Layout

    run_bot.py                 watch the bot play one battle
    example_bot.py             a simple bot to copy and make your own
    mango_pomdp/battle.py      the battle simulator, and View: what a player sees
    mango_pomdp/gamedata.py    Pokémon, moves, types and the damage formula, from PvPoke's data in data/
    mango_pomdp/team_prior.py  the prior over a team and its movesets, and over PvPoke's list of top teams
    mango_pomdp/belief.py      energy counting and the particle belief
    mango_pomdp/planner.py     the rollout planner that POMCP builds on
    mango_pomdp/pomcp.py       POMCP, and the trees over both sides' decisions
    mango_pomdp/policies.py    the heuristic styles and the rollout policy
    mango_pomdp/match.py       players by name (make_player) and one battle (play)
    experiments/arena.py       the arena; arena_web.py and build_web.py make the website
    experiments/head_to_head.py  one player against another
    tests/                     python3 -m unittest discover tests
    data/                      PvPoke's data and its top teams
    .vscode/launch.json        the VS Code launch configurations
    NOTES.md                   the full lab notes: every experiment, in order

## License

MIT (`LICENSE`). The Pokémon and team data in `data/` comes from [PvPoke](https://github.com/pvpoke/pvpoke),
under its MIT license (`data/PVPOKE_LICENSE`). Pokémon and Pokémon GO are trademarks of Nintendo,
Creatures, GAME FREAK, The Pokémon Company and Niantic. This project isn't affiliated with or endorsed by
any of them.
