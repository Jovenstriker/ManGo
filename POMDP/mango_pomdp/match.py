"""Playing battles: building players by name and running one battle between two of them."""
from __future__ import annotations

import importlib.util
import os

from .battle import Battle
from .gamedata import GameData, TopTeam
from .planner import SWITCH_AT, Planner
from .pomcp import POMCP
from .policies import STYLES, Heuristic, RandomPlayer
from .team_prior import TeamListPrior, TeamPrior, TeamSpec, build_team

PLAYERS = ("random", *STYLES, "planner", "planner-flat", "planner-1style", "planner-list", "oracle",
           "planner-learned", "planner-list-learned", "planner-mixed", "planner-list-mixed",
           "pomcp", "pomcp-mixed", "pomcp-list-mixed", "planner-mirror", "planner-list-mirror", "planner-list-mirror-20",
           "equilibrium", "equilibrium-list", "quantal", "quantal-list", "pomcp-list-both", "pomcp-list-both-all", "pomcp-rt")

# How sharp the quantal players take you to be (equilibrium.solve_logit): an option worth 0.1 more to
# you (about 5 points of win chance) is e^(0.1 × QUANTAL_LAM) times as likely.
QUANTAL_LAM = 10.0


POMCP_SETTINGS = {"depth": int, "c": float, "lean": float, "fpu": float, "z_switch": float, "ms": float, "rollouts": int,
                  "react": float, "bar": int, "spread": float}

# The bot for real time in the arena and website (realtime.RealTime): pomcp-list-both-all:z_switch=2,
# thinking while the game waits.
REAL_TIME = "pomcp-rt"


def pomcp_settings(text: str) -> dict:
    """"depth=4,lean=0.75" -> {"depth": 4, "lean": 0.75}: POMCP's settings, from a player name."""
    out = {}
    for part in filter(None, text.split(",")):
        key, _, value = part.partition("=")
        if key not in POMCP_SETTINGS:
            raise ValueError(f"unknown POMCP setting {key!r}; pick from {tuple(POMCP_SETTINGS)}")
        out[key] = POMCP_SETTINGS[key](value)
    return out


class OutsideBot:
    """A bot from someone's own file (a class named Bot, made as Bot(seed), with act(view), shield(view)
    and replace(view), and optionally start(side) and observe(events)). Its shield call isn't told which
    move is coming, as in the game: you only know that one is."""

    def __init__(self, bot, name: str):
        self.bot, self.name = bot, name

    def start(self, side: int) -> None:
        self.side = side
        if hasattr(self.bot, "start"):
            self.bot.start(side)

    def observe(self, events) -> None:
        if hasattr(self.bot, "observe"):
            self.bot.observe(events)

    def act(self, view):
        return self.bot.act(view)

    def shield(self, view, move) -> bool:
        return bool(self.bot.shield(view))

    def replace(self, view) -> int:
        return self.bot.replace(view)


_bot_files: dict[str, object] = {}


def bot_file(path: str):
    """The module in a bot's file, loaded once."""
    full = os.path.abspath(path)
    if full not in _bot_files:
        spec = importlib.util.spec_from_file_location(os.path.splitext(os.path.basename(full))[0], full)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if not hasattr(module, "Bot"):
            raise ValueError(f"{path} has no class named Bot")
        _bot_files[full] = module
    return _bot_files[full]


def valid_player(name: str) -> bool:
    if name.endswith(".py"):
        return os.path.isfile(name)
    name, _, settings = name.partition(":")
    base, _, switch_at = name.partition("@")
    if settings:
        try:
            pomcp_settings(settings)
        except ValueError:
            return False
    return base in PLAYERS and (not switch_at or (base not in ("random", *STYLES) and switch_at in SWITCH_AT)) \
        and (not settings or base.startswith("pomcp"))


def make_player(name: str, gd: GameData, prior: TeamPrior, seed: int,
                truth: TeamSpec | None = None, truth_style: str | None = None, rollouts: int = 12,
                teams: list[TopTeam] | None = None, listed_share: float = 1.0):
    """`truth` and `truth_style` (the opponent's real team and style) are only read by "oracle".
    `teams` is the list of teams "planner-list" knows the opponent picks from, and `listed_share`
    the chance their team is on it at all (team_prior.TeamListPrior).

    A planner's name can end in "@start", "@zero-turn", "@catch" or "@any" for when it considers
    switching (planner.SWITCH_AT); the default is any: every legal action, every free turn.
    A POMCP player's name can end in its settings after a colon, e.g. "pomcp-list-mixed:depth=4,lean=0.75"
    (POMCP_SETTINGS: tree depth, exploration c, prior lean on the rollout policy, fpu, z_switch, the
    bar a switch must clear, ms, the most milliseconds a decision may take, and rollouts, which overrides
    `rollouts`, so two players in one match can think differently hard: planner.Planner). "pomcp-rt" is
    the real-time bot (realtime.RealTime), which also takes react, the most milliseconds an action may
    take once it's asked. bar and spread are for a screen that shows their HP only as a bar of that many
    steps and doesn't show their stats (screen.HPBar): each round draws their HP from the step shown and
    their attack and defense from within ±spread (planner.Planner._blur).

    A name ending in ".py" is the path to your own bot's file (OutsideBot)."""
    if name.endswith(".py"):
        return OutsideBot(bot_file(name).Bot(seed), name)
    full = name
    name, _, settings = name.partition(":")
    name, _, switch_at = name.partition("@")
    kw = {"switch_at": switch_at} if switch_at else {}
    if settings:
        if not name.startswith("pomcp"):
            raise ValueError(f"settings after ':' are only for POMCP players, not {full!r}")
        kw.update(pomcp_settings(settings))
        if "react" in kw:
            if not name.startswith(REAL_TIME):
                raise ValueError(f"react is only for {REAL_TIME}, not {full!r}")
            kw["react"] /= 1000
        if "ms" in kw:
            kw["time_limit"] = kw.pop("ms") / 1000
        if "bar" in kw:
            kw["hp_bar"] = kw.pop("bar")
        rollouts = kw.pop("rollouts", rollouts)
        name_kw = {"name": full}
    else:
        name_kw = {"name": name}
    if name == "random":
        return RandomPlayer(seed)
    if name in STYLES:
        return Heuristic(name, seed=seed)
    if name == "planner":
        return Planner(gd, prior, rollouts=rollouts, seed=seed, **kw)
    if name == "planner-flat":
        # No structure: flat prior over the top 100, and every opponent assumed to be a baiter.
        flat = TeamPrior(gd, top_n=prior.pool.__len__(), structured=False)
        return Planner(gd, flat, rollouts=rollouts, styles=("baiter",), seed=seed, name=name, **kw)
    if name == "planner-1style":
        return Planner(gd, prior, rollouts=rollouts, styles=("baiter",), seed=seed, name=name, **kw)
    if name == "planner-learned":   # rollouts against the opponent model fitted on your recordings
        return Planner(gd, prior, rollouts=rollouts, styles=("learned",), seed=seed, name=name, **kw)
    if name == "planner-list-learned":
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts, styles=("learned",),
                       seed=seed, name=name, **kw)
    if name == "planner-mixed":    # the four styles and the learned opponent, weighed by the belief
        return Planner(gd, prior, rollouts=rollouts, styles=STYLES + ("learned",), seed=seed, name=name, **kw)
    if name == "planner-list-mixed":
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts,
                       styles=STYLES + ("learned",), seed=seed, name=name, **kw)
    if name == "planner-list":
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts, seed=seed, name=name, **kw)
    # Each decision played as a game against an opponent who plays their best (equilibrium.py).
    if name == "equilibrium":
        from .equilibrium import Equilibrium
        return Equilibrium(gd, prior, rollouts=rollouts, seed=seed, name=name, **kw)
    if name == "equilibrium-list":
        from .equilibrium import Equilibrium
        return Equilibrium(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts, seed=seed, name=name, **kw)
    # The opponent assumed to play like the planner itself, and a 1v1 endgame played exactly.
    if name == "planner-mirror":
        return Planner(gd, prior, rollouts=rollouts, styles=("mirror",), endgame=True, seed=seed, name=name, **kw)
    if name == "quantal":   # the equilibrium player, taking you to pick by situation, better options likelier
        from .equilibrium import Equilibrium
        return Equilibrium(gd, prior, rollouts=rollouts, seed=seed, name=name, lam=QUANTAL_LAM, **kw)
    if name == "quantal-list":
        from .equilibrium import Equilibrium
        return Equilibrium(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts,
                           seed=seed, name=name, lam=QUANTAL_LAM, **kw)
    if name == "planner-list-mirror-20":
        # The same, but in its rollouts you choose at random a fifth of the time: it expects you to play
        # well by the situation, with no type, without betting everything on your exact reply.
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts,
                       styles=("mirror",), endgame=True, mirror_eps=0.2, seed=seed, name=name, **kw)
    if name == "planner-list-mirror":
        return Planner(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts, styles=("mirror",),
                       endgame=True, seed=seed, name=name, **kw)
    # POMCP: the same planners with a search tree over your later decisions (pomcp.py).
    if name == "pomcp":
        return POMCP(gd, prior, rollouts=rollouts, seed=seed, **name_kw, **kw)
    if name == "pomcp-mixed":
        return POMCP(gd, prior, rollouts=rollouts, styles=STYLES + ("learned",), seed=seed, **name_kw, **kw)
    if name in ("pomcp-list-both", "pomcp-list-both-all"):
        # A search tree over its decisions and yours: your charged-move choices (and, "-all", your
        # switches and picks) come from the search, not a model of you; the rest of your play is the
        # mirror opponent's, 20% random. Shields blind to which move is coming, its own included.
        from .pomcp import POMCPBoth
        return POMCPBoth(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts,
                         styles=("mirror",), mirror_eps=0.2, all_decisions=name.endswith("-all"), seed=seed,
                         **name_kw, **kw)
    if name == REAL_TIME:
        # pomcp-list-both-all:z_switch=2, thinking while the arena waits (realtime.py).
        from .realtime import RealTime
        kw.setdefault("z_switch", 2.0)
        return RealTime(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts,
                        styles=("mirror",), mirror_eps=0.2, all_decisions=True, seed=seed, **name_kw, **kw)
    if name == "pomcp-list-mixed":
        return POMCP(gd, TeamListPrior(gd, teams, fallback=prior, listed_share=listed_share), rollouts=rollouts,
                     styles=STYLES + ("learned",), seed=seed, **name_kw, **kw)
    if name == "oracle":
        return Planner(gd, prior, rollouts=rollouts, seed=seed, oracle=(truth, truth_style), name=name, **kw)
    raise ValueError(f"unknown player {name!r}; pick from {PLAYERS}")


def play(gd: GameData, teams: list[TeamSpec], players: list, seed: int) -> Battle:
    battle = Battle([build_team(gd, teams[0]), build_team(gd, teams[1])], seed=seed)
    for side, p in enumerate(players):
        if hasattr(p, "start"):
            p.start(side)
    observers = [p for p in players if hasattr(p, "observe")]
    for o in observers:
        o.observe(battle.log)
    battle.play(players, observers)
    return battle
