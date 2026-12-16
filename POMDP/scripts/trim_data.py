"""Builds a POMDP/data/<format>.json from PvPoke's full game master and one format's rankings.

    python3 -I POMDP/scripts/trim_data.py gamemaster.json rankings-1500.json POMDP/data/great_league.json
    python3 -I POMDP/scripts/trim_data.py gamemaster.json mega-1500.json POMDP/data/mega_great_league.json \
        --teams POMDP/data/mega_great_league_top_teams.csv

The app's copy (App/ManGo/Resources) is trimmed to what energy counting needs. The simulator
also needs base stats, types, move power and buffs, so it keeps its own file. For each of the
top TOP_N ranked Pokémon it keeps the CP 1500 stats PvPoke ranks with, the moves people actually
run (with PvPoke's usage counts, which the team prior samples from), and PvPoke's 5 hardest
counters (the prior uses them to tell balanced teams from lopsided ones).

`--teams` reads a PvPoke top teams export (a "Team" column like "Altaria DB/Ft/M Melmetal
TS/DbI/DyP ..."), decodes each Pokémon and its abbreviated moves against the game master, and
saves the teams too. Every Pokémon and move on them is kept, however low it ranks.

Species whose form changes mid-battle get an "ability" the simulator implements:
  disguise       Mimikyu: the first unshielded charged move it takes deals 1 damage
  gulp_missile   Cramorant: after Dive or Surf, the next unshielded charged move it takes fires back
  hunger_switch  Morpeko: toggles form after every charged move, which changes Aura Wheel's type
  stance_change  Aegislash: Shield form turns to Blade form as it throws, back as it shields; its fast
                 moves change with the form, and "formStats" has Blade form's attack and defense
  shields_down   Minior: Meteor form ("formStats") until a hit leaves it under half HP, then Core
"""
import argparse
import csv
import json
import math
import re
from pathlib import Path

TOP_N = 200
# Moves used in fewer than this share of a species' battles are left out of its prior.
MIN_SHARE = 0.03
SHADOW_ATK, SHADOW_DEF = 1.2, 0.83333331
# PvPoke's CP multipliers (Pokemon.js), for levels 1 to 55 by half levels: a form's stats at its own level.
CPM = [
    0.093999997, 0.135137431, 0.166397870, 0.192650914, 0.215732470, 0.236572655,
    0.255720049, 0.273530381, 0.290249884, 0.306057381, 0.321087599, 0.335445032,
    0.349212676, 0.362457749, 0.375235587, 0.387592411, 0.399567276, 0.411193550,
    0.422500014, 0.432926413, 0.443107545, 0.453059954, 0.462798387, 0.472336078,
    0.481684953, 0.490855810, 0.499858439, 0.508701757, 0.517393947, 0.525942509,
    0.534354329, 0.542635762, 0.550792694, 0.558830599, 0.566754520, 0.574569148,
    0.582278907, 0.589887912, 0.597400010, 0.604823658, 0.612157285, 0.619404111,
    0.626567125, 0.633649182, 0.640652955, 0.647580963, 0.654435635, 0.661219264,
    0.667934000, 0.674581899, 0.681164920, 0.687684906, 0.694143653, 0.700542893,
    0.706884205, 0.713169102, 0.719399095, 0.725575617, 0.731700003, 0.734741011,
    0.737769485, 0.740785575, 0.743789434, 0.746781209, 0.749761045, 0.752729105,
    0.755685508, 0.758630367, 0.761563838, 0.764486065, 0.767397165, 0.770297274,
    0.773186505, 0.776064946, 0.778932750, 0.781790065, 0.784636974, 0.787473584,
    0.790300012, 0.792803951, 0.795300007, 0.797803921, 0.800300002, 0.802803892,
    0.805299997, 0.807803863, 0.810299993, 0.812803835, 0.815299988, 0.817803807,
    0.820299983, 0.822803779, 0.825299978, 0.827803751, 0.830299973, 0.832803753,
    0.835300028, 0.837803756, 0.840300024, 0.842803729, 0.845300019, 0.847803702,
    0.850300014, 0.852803676, 0.855300009, 0.857803650, 0.860300004, 0.862803624,
    0.865300000,
]

ap = argparse.ArgumentParser()
ap.add_argument("gamemaster", type=Path)
ap.add_argument("rankings", type=Path)
ap.add_argument("out", type=Path)
ap.add_argument("--teams", type=Path, help="PvPoke top teams CSV to decode and keep")
ap.add_argument("--species-teams", type=Path,
                help='CSV of teams by species ("side", "team" as "A; B; C", "battles"), given '
                     "PvPoke's recommended movesets")
ap.add_argument("--extra-species", default="",
                help="comma-separated species ids to keep too (say, ones in your own battles)")
ap.add_argument("--keep", type=Path,
                help="an earlier data file whose Pokémon and moves are kept exactly as they are; only "
                     "what it lacks comes from this game master (so earlier results stay valid)")
args = ap.parse_args()

gm = json.loads(args.gamemaster.read_text())
rankings = json.loads(args.rankings.read_text())
species_by_id = {p["speciesId"]: p for p in gm["pokemon"]}
moves_by_id = {m["moveId"]: m for m in gm["moves"]}
ranked = {r["speciesId"]: (rank, r) for rank, r in enumerate(rankings, start=1)}


# Top teams ----------------------------------------------------------------------------------

def abbreviation(m):
    """PvPoke's: its own when the game master has one, else the initials of the move id."""
    return m.get("abbreviation") or "".join(w[0] for w in m["moveId"].split("_"))


def decode_teams(path):
    names = species_ids()
    teams = []
    for row in csv.DictReader(path.open()):
        members = []
        for name, moves in re.findall(r"(.+?) (\S+/\S+/\S+)\s*", row["Team"]):
            sid = names[name.strip()]
            p = species_by_id[sid]
            pools = (set(p["fastMoves"]) | set(p.get("eliteMoves", [])),
                     set(p["chargedMoves"]) | set(p.get("eliteMoves", [])) | set(p.get("extraChargedMoves", [])))
            ids = []
            for i, a in enumerate(moves.split("/")):
                hits = [m for m in pools[min(i, 1)] if m in moves_by_id and abbreviation(moves_by_id[m]) == a]
                if len(hits) != 1:
                    raise SystemExit(f"can't decode {a!r} for {name}: {hits}")
                ids.append(hits[0])
            members.append({"id": sid, "fast": ids[0], "charged": ids[1:]})
        teams.append({"members": members, "rating": float(row["Team Rating"]),
                      "usage": float(row["Usage"].rstrip("%")) / 100})
    return teams


def species_ids():
    # Rankings name shadows ("Hydreigon (Shadow)"); the game master's names win where both exist.
    names = {r["speciesName"]: r["speciesId"] for r in rankings}
    names.update({p["speciesName"]: p["speciesId"] for p in gm["pokemon"]})
    return names


def moveset_of(r):
    """PvPoke's recommended moveset, without the "none" it lists for a Pokémon with one charged move."""
    return [m for m in r["moveset"] if m != "none"]


def species_teams(path):
    """Teams known only by species (a player's own battles): PvPoke's recommended moveset each."""
    names = species_ids()
    out = []
    for row in csv.DictReader(path.open()):
        members = []
        for name in row["team"].split(";"):
            sid = names[name.strip()]
            moveset = moveset_of(ranked[sid][1])
            members.append({"id": sid, "fast": moveset[0], "charged": moveset[1:3]})
        out.append({"members": members, "rating": 0.0, "usage": 0.0, "source": row["side"],
                    "battles": int(row["battles"])})
    return out


teams = decode_teams(args.teams) if args.teams else []
for t in teams:
    t["source"] = "pvpoke"
teams += species_teams(args.species_teams) if args.species_teams else []
required = {}
for t in teams:   # PvPoke's teams first, so their movesets are the ones kept for the prior
    for m in t["members"]:
        required.setdefault(m["id"], m)


# Pokémon ------------------------------------------------------------------------------------

def common(entries):
    # Only moves the game master has (its rankings can name one it has dropped), shares among those.
    entries = [{**e, "uses": e.get("uses") or 0} for e in entries if e["moveId"] in moves_by_id]
    total = sum(e["uses"] for e in entries) or 1
    kept = {e["moveId"]: e["uses"] for e in entries if e["uses"] / total >= MIN_SHARE}
    return kept or {e["moveId"]: e["uses"] for e in entries[:1]}


def ability(p):
    """The simulator's name for a form change, and moves that change with the form."""
    fc = p.get("formChange")
    if not fc:
        return None, {}
    if fc.get("effect") == "protect":
        return "disguise", {}
    if fc.get("moveIDs") and p["speciesId"].startswith("cramorant"):
        return "gulp_missile", {}
    if fc.get("type") == "toggle":
        # Moves the other form has under the same name (Aura Wheel: Electric <-> Dark).
        other = species_by_id[fc["alternativeFormId"]]
        mine = {moves_by_id[m]["name"]: m for m in p["chargedMoves"]}
        alt = {mine[moves_by_id[m]["name"]]: m for m in other["chargedMoves"]
               if moves_by_id[m]["name"] in mine and mine[moves_by_id[m]["name"]] != m}
        return "hunger_switch", alt
    if fc.get("trigger") == "activate_charged":
        # Aegislash: the fast moves Blade form has under the same name (Shield form's deal 1 damage).
        other = species_by_id[fc["alternativeFormId"]]
        mine = {moves_by_id[m]["name"]: m for m in p["fastMoves"]}
        alt = {mine[moves_by_id[m]["name"]]: m for m in other["fastMoves"]
               if moves_by_id[m]["name"] in mine and mine[moves_by_id[m]["name"]] != m}
        return "stance_change", alt
    if fc.get("trigger") == "battle_start" and species_by_id[fc["alternativeFormId"]].get("formChange", {}).get(
            "trigger") == "hp":
        return "shields_down", {}
    return None, {}


def form_stats(p, kind):
    """The other form's attack and defense at CP 1500, as PvPoke's getFormStats gives them: the same
    IVs at that form's own level (Aegislash's Blade: half the level plus one; Minior's Meteor: 47/25 of
    it plus one, to the half level below), lowered until the form is at or under 1500 CP."""
    if kind not in ("stance_change", "shields_down"):
        return {}
    level, a, d, h = p["defaultIVs"]["cp1500"]
    other = species_by_id[p["formChange"]["alternativeFormId"]]
    if kind == "stance_change":
        name, level, step = "blade", math.ceil(level * 0.5) + 1, 1
    else:
        name, level, step = "meteor", math.floor((47 * level / 25 + 1) * 2) / 2, 0.5   # Minior by half levels
    b = other["baseStats"]
    level = min(level, 55)
    while level >= 1:
        c = CPM[round((level - 1) * 2)]
        cp = math.floor((b["atk"] + a) * (b["def"] + d) ** 0.5 * (b["hp"] + h) ** 0.5 * c * c / 10)
        if cp <= 1500:
            return {name: [round((b["atk"] + a) * c, 3), round((b["def"] + d) * c, 3)]}
        level -= step
    return {}


keep = [sid for sid, (rank, _) in ranked.items() if rank <= TOP_N]
keep += [sid for sid in required if sid not in keep]
keep += [sid for sid in filter(None, args.extra_species.split(",")) if sid not in keep]
pokemon, used_moves = [], set()
for sid in keep:
    rank, r = ranked[sid]
    p = species_by_id[sid]
    shadow = sid.endswith("_shadow")
    fast = common(r["moves"]["fastMoves"])
    charged = common(r["moves"]["chargedMoves"])
    # PvPoke's recommended moveset and any top-team moveset always make the cut.
    picks = [moveset_of(r)] + ([[required[sid]["fast"], *required[sid]["charged"]]] if sid in required else [])
    for moveset in picks:
        fast.setdefault(moveset[0], 1)
        for m in moveset[1:]:
            charged.setdefault(m, 1)
    charged.pop("FRUSTRATION", None)
    kind, alt = ability(p)
    used_moves.update(fast, charged, alt.values())
    entry = {
        "id": sid,
        "name": p["speciesName"],
        "dex": p["dex"],
        "rank": rank,
        "types": [t for t in p["types"] if t != "none"],
        # Stats at PvPoke's default CP 1500 IVs. Shadows hit harder and take more damage.
        "atk": round(r["stats"]["atk"] * (SHADOW_ATK if shadow else 1), 3),
        "def": round(r["stats"]["def"] * (SHADOW_DEF if shadow else 1), 3),
        "hp": r["stats"]["hp"],
        "fast": fast,
        "charged": charged,
        "moveset": moveset_of(r)[:3],
        "counters": [c["opponent"] for c in r.get("counters", [])],
    }
    if kind:
        entry["ability"] = kind
    if alt:
        entry["formMoves"] = alt
    if form_stats(p, kind):
        entry["formStats"] = form_stats(p, kind)
    pokemon.append(entry)


def trim_move(m):
    out = {k: m[k] for k in ("moveId", "name", "type", "power", "energy", "energyGain", "turns")}
    if "buffs" in m:
        target = m["buffTarget"]
        out["buffChance"] = float(m["buffApplyChance"])
        out["buffSelf"] = m.get("buffsSelf", m["buffs"] if target == "self" else [0, 0])
        out["buffOpponent"] = m.get("buffsOpponent", m["buffs"] if target == "opponent" else [0, 0])
    return out


moves = [trim_move(moves_by_id[m]) for m in sorted(used_moves)]
extra = [sid for sid in filter(None, args.extra_species.split(","))]
source = (f"PvPoke gamemaster {gm.get('timestamp', '')}, {args.rankings.name} (top {TOP_N}"
          + (f", plus every Pokémon on {len(teams)} teams" if teams else "")
          + (f", plus {len(extra)} more asked for" if extra else "") + ")")
if args.keep:
    kept = json.loads(args.keep.read_text())
    old_p = {p["id"] for p in kept["pokemon"]}
    old_m = {m["moveId"] for m in kept["moves"]}
    added_p = [p for p in pokemon if p["id"] not in old_p]
    added_m = [m for m in moves if m["moveId"] not in old_m]
    pokemon = kept["pokemon"] + added_p
    moves = kept["moves"] + added_m
    source = (f"{kept['source']}; plus {len(added_p)} Pokémon and {len(added_m)} moves from PvPoke gamemaster "
              f"{gm.get('timestamp', '')} for {len(teams)} teams")
data = {"source": source, "pokemon": pokemon, "moves": moves}
if teams:
    data["teams"] = teams
args.out.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
print(f"{len(pokemon)} Pokémon, {len(moves)} moves" + (f", {len(teams)} teams" if teams else "")
      + f" -> {args.out}")
