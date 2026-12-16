"""Game data for a 1500 CP format and the damage formula, following PvPoke's DamageCalculator.

    damage = floor(power × STAB × attack / defense × effectiveness × 0.5 × 1.3) + 1

Attack and defense include buff stages ((4 + s) / 4 up, 4 / (4 − s) down) and the shadow
multipliers, which the data files already fold into each shadow's stats. Charge Move Priority
goes by the Attack stat before both (`Species.cmp_atk`).

One file per format, built by scripts/update_data.sh:
  great_league        PvPoke's Great League rankings (the default)
  mega_great_league   PvPoke's Mega Great League rankings, plus its top teams
`use(name)` switches the format `load()` returns, for code that doesn't pass a GameData around, and
`with using_data(gd):` makes `load()` return a GameData of your own for a while (say, one a phone's own move
numbers were laid over), in this thread or task only.
"""
from __future__ import annotations

import json
import math
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA = DATA_DIR / "great_league.json"

BONUS = 1.2999999523162841796875
STAB = 1.2000000476837158203125
SE, NVE, IMMUNE = 1.60000002384185791015625, 0.625, 0.390625
MAX_ENERGY = 100
MAX_STAGE = 4
SHADOW_ATK = 1.2   # a shadow's attack bonus, as scripts/trim_data.py folds it into the data

# Attacking type -> {defending type: multiplier}; anything missing is 1.
_S, _N, _X = SE, NVE, IMMUNE
TYPE_CHART: dict[str, dict[str, float]] = {
    "normal": {"rock": _N, "ghost": _X, "steel": _N},
    "fire": {"fire": _N, "water": _N, "grass": _S, "ice": _S, "bug": _S, "rock": _N, "dragon": _N, "steel": _S},
    "water": {"fire": _S, "water": _N, "grass": _N, "ground": _S, "rock": _S, "dragon": _N},
    "electric": {"water": _S, "electric": _N, "grass": _N, "ground": _X, "flying": _S, "dragon": _N},
    "grass": {"fire": _N, "water": _S, "grass": _N, "poison": _N, "ground": _S, "flying": _N, "bug": _N,
              "rock": _S, "dragon": _N, "steel": _N},
    "ice": {"fire": _N, "water": _N, "grass": _S, "ice": _N, "ground": _S, "flying": _S, "dragon": _S, "steel": _N},
    "fighting": {"normal": _S, "ice": _S, "poison": _N, "flying": _N, "psychic": _N, "bug": _N, "rock": _S,
                 "ghost": _X, "dark": _S, "steel": _S, "fairy": _N},
    "poison": {"grass": _S, "poison": _N, "ground": _N, "rock": _N, "ghost": _N, "steel": _X, "fairy": _S},
    "ground": {"fire": _S, "electric": _S, "grass": _N, "poison": _S, "flying": _X, "bug": _N, "rock": _S, "steel": _S},
    "flying": {"electric": _N, "grass": _S, "fighting": _S, "bug": _S, "rock": _N, "steel": _N},
    "psychic": {"fighting": _S, "poison": _S, "psychic": _N, "dark": _X, "steel": _N},
    "bug": {"fire": _N, "grass": _S, "fighting": _N, "poison": _N, "flying": _N, "psychic": _S, "ghost": _N,
            "dark": _S, "steel": _N, "fairy": _N},
    "rock": {"fire": _S, "ice": _S, "fighting": _N, "ground": _N, "flying": _S, "bug": _S, "steel": _N},
    "ghost": {"normal": _X, "psychic": _S, "ghost": _S, "dark": _N},
    "dragon": {"dragon": _S, "steel": _N, "fairy": _X},
    "dark": {"fighting": _N, "psychic": _S, "ghost": _S, "dark": _N, "fairy": _N},
    "steel": {"fire": _N, "water": _N, "electric": _N, "ice": _S, "rock": _S, "steel": _N, "fairy": _S},
    "fairy": {"fire": _N, "fighting": _S, "poison": _N, "dragon": _S, "dark": _S, "steel": _N},
}
TYPES = tuple(TYPE_CHART)


def effectiveness(move_type: str, defender_types: tuple[str, ...]) -> float:
    m = 1.0
    for t in defender_types:
        m *= TYPE_CHART[move_type].get(t, 1.0)
    return m


def stage_multiplier(stage: int) -> float:
    return (4 + stage) / 4 if stage > 0 else 4 / (4 - stage)


@dataclass(frozen=True, slots=True)
class Move:
    id: str
    name: str
    type: str
    power: int
    energy: int        # cost, for a charged move
    energy_gain: int   # for a fast move
    turns: int         # fast move length in 0.5s turns
    buff_chance: float = 0.0
    buff_self: tuple[int, int] = (0, 0)       # (attack, defense) stage changes
    buff_opponent: tuple[int, int] = (0, 0)

    @property
    def is_fast(self) -> bool:
        return self.energy_gain > 0


@dataclass(frozen=True, slots=True)
class TopTeam:
    spec: tuple[tuple[str, str, tuple[str, ...]], ...]   # ((species id, fast id, (charged ids)), ...)
    rating: float     # PvPoke's team rating
    usage: float      # share of PvPoke's training battles
    source: str = "pvpoke"   # "pvpoke" (the top teams export), "mine" or "faced" (your own battles)
    battles: int = 0         # for "mine" and "faced": how many of your battles it was in

    @property
    def species(self) -> tuple[str, ...]:
        return tuple(sid for sid, _, _ in self.spec)


@dataclass(frozen=True, slots=True)
class Species:
    id: str
    name: str
    dex: int
    rank: int
    types: tuple[str, ...]
    atk: float
    def_: float
    hp: int
    fast_usage: tuple[tuple[str, int], ...]     # (move id, PvPoke usage count)
    charged_usage: tuple[tuple[str, int], ...]
    moveset: tuple[str, ...]                    # PvPoke's recommended [fast, charged, charged]
    counters: tuple[str, ...] = field(default=())
    ability: str = ""     # a form change: disguise, gulp_missile, hunger_switch, stance_change, shields_down
    form_moves: tuple[tuple[str, str], ...] = ()   # (move, the other form's version of it)
    # (form, attack ×, defense ×): another form's stats as multiples of these (Aegislash's Blade,
    # Minior's Meteor); HP stays.
    form_scale: tuple[tuple[str, float, float], ...] = ()

    def base_id(self, move_id: str) -> str:
        """A move as the default form knows it (Aegislash's Blade-form Psycho Cut is Shield form's
        Aegislash Charge Psycho Cut), for telling what a Pokémon runs from what it was seen using."""
        return next((a for a, b in self.form_moves if b == move_id), move_id)

    @property
    def cmp_atk(self) -> float:
        """The Attack stat before the shadow bonus (which `atk` includes): what CMP goes by."""
        return round(self.atk / SHADOW_ATK, 3) if self.id.endswith("_shadow") else self.atk

    @property
    def weaknesses(self) -> frozenset[str]:
        return frozenset(t for t in TYPES if effectiveness(t, self.types) > 1.01)


class GameData:
    def __init__(self, path: Path = DATA):
        raw = json.loads(Path(path).read_text())
        self.moves: dict[str, Move] = {}
        for m in raw["moves"]:
            self.moves[m["moveId"]] = Move(
                m["moveId"], m["name"], m["type"], m["power"], m["energy"], m["energyGain"], m["turns"],
                m.get("buffChance", 0.0), tuple(m.get("buffSelf", (0, 0))), tuple(m.get("buffOpponent", (0, 0))))
        self.species: dict[str, Species] = {}
        for p in raw["pokemon"]:
            self.species[p["id"]] = Species(
                p["id"], p["name"], p["dex"], p["rank"], tuple(p["types"]), p["atk"], p["def"], p["hp"],
                tuple(p["fast"].items()), tuple(p["charged"].items()), tuple(p["moveset"]), tuple(p["counters"]),
                p.get("ability", ""), tuple(p.get("formMoves", {}).items()),
                tuple((f, a / p["atk"], d / p["def"]) for f, (a, d) in p.get("formStats", {}).items()))
        self.ranked = sorted(self.species.values(), key=lambda s: s.rank)
        # A format's teams, when its file has them, lead first: PvPoke's top teams (in the export's
        # order, so index k is CSV row k + 1), then your own teams and the teams you faced.
        self.teams: list[TopTeam] = [
            TopTeam(tuple((m["id"], m["fast"], tuple(m["charged"])) for m in t["members"]), t["rating"], t["usage"],
                    t.get("source", "pvpoke"), t.get("battles", 0))
            for t in raw.get("teams", [])]

    def team_pool(self, source: str) -> list[int]:
        """Indices of the teams from one source ("pvpoke", "mine", "faced"), or "all"."""
        return [k for k, t in enumerate(self.teams) if source == "all" or t.source == source]

    def recommended(self, species_id: str) -> tuple[Move, tuple[Move, ...]]:
        s = self.species[species_id]
        return self.moves[s.moveset[0]], tuple(self.moves[m] for m in s.moveset[1:] if m in self.moves)


@lru_cache(maxsize=1 << 18)
def damage(move: Move, attacker: Species, defender: Species, atk_stage: int = 0, def_stage: int = 0) -> int:
    stab = STAB if move.type in attacker.types else 1.0
    atk = attacker.atk * stage_multiplier(atk_stage)
    df = defender.def_ * stage_multiplier(def_stage)
    return math.floor(move.power * stab * atk / df * effectiveness(move.type, defender.types) * 0.5 * BONUS) + 1


_loaded: dict[str, GameData] = {}
_current = "great_league"
_using: ContextVar[GameData | None] = ContextVar("mango_using_data", default=None)


def load(name: str | None = None) -> GameData:
    """A format's data (the current one by default), loaded once per process. Inside `using_data(gd)`,
    the current one is gd."""
    if name is None and (data := _using.get()) is not None:
        return data
    name = name or _current
    if name not in _loaded:
        _loaded[name] = GameData(DATA_DIR / f"{name}.json")
    return _loaded[name]


@contextmanager
def using_data(data: GameData):
    """`load()` returns `data` until the block ends (in this thread or task only; `load(name)` with a name
    still loads that format). For a caller with its own GameData, so the code that calls load() plays by it."""
    token = _using.set(data)
    try:
        yield data
    finally:
        _using.reset(token)


def use(name: str) -> GameData:
    """Makes `name` the format `load()` returns, and returns it."""
    global _current
    _current = name
    return load(name)
