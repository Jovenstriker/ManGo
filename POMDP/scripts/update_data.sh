#!/bin/bash
# Downloads PvPoke's full game master and rankings and trims them into data/:
#   great_league.json        Great League rankings
#   mega_great_league.json   Mega Great League rankings, plus the teams in mega_great_league_top_teams.csv
#                            and mega_great_league_faced_teams.csv (yours and the ones you faced)
#   holiday_cup.json         Holiday Cup: Great League Edition rankings (PvPoke has no top teams for it)
# Every Pokémon the files have now is kept, with the new numbers, even if it left the top 200: tests,
# recorded battles and your teams name them. To keep the old numbers for earlier results, copy the old
# files first (as great_league_2026_11.json); gamedata.use("great_league_2026_11") loads one.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
BASE=https://raw.githubusercontent.com/pvpoke/pvpoke/master/src/data
curl -fsSL "$BASE/gamemaster.json" -o "$tmp/gamemaster.json"
curl -fsSL "$BASE/rankings/all/overall/rankings-1500.json" -o "$tmp/rankings-1500.json"
curl -fsSL "$BASE/rankings/mega/overall/rankings-1500.json" -o "$tmp/mega-1500.json"
curl -fsSL "$BASE/rankings/holiday/overall/rankings-1500.json" -o "$tmp/holiday-1500.json"
species() { python3 -I -c 'import json, sys; print(",".join(p["id"] for p in json.load(open(sys.argv[1]))["pokemon"]))' "$1"; }
python3 -I scripts/trim_data.py "$tmp/gamemaster.json" "$tmp/rankings-1500.json" data/great_league.json \
    --extra-species "$(species data/great_league.json)"
python3 -I scripts/trim_data.py "$tmp/gamemaster.json" "$tmp/mega-1500.json" data/mega_great_league.json \
    --teams data/mega_great_league_top_teams.csv --species-teams data/mega_great_league_faced_teams.csv \
    --extra-species "$(species data/mega_great_league.json)"
python3 -I scripts/trim_data.py "$tmp/gamemaster.json" "$tmp/holiday-1500.json" data/holiday_cup.json \
    --extra-species "$(species data/holiday_cup.json)"
ls -lh data
