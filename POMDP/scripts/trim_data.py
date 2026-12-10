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
"""
import argparse
import csv
import json
import re
from pathlib import Path

TOP_N = 200
# Moves used in fewer than this share of a species' battles are left out of its prior.
MIN_SHARE = 0.03
SHADOW_ATK, SHADOW_DEF = 1.2, 0.83333331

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
    return None, {}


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
