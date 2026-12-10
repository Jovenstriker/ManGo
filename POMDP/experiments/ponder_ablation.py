"""Does thinking ahead matter for pomcp-rt as the phone trial of 2026-12-09 ran it?

On the phone (Solaceonx/pokemon_go, branch mango-phone-integration), pomcp-rt ran with the settings of that
project's bridge (scripts/live/mango_engine.py): 48 particles, tree depth 4, switches weighed only at a new
matchup or in a pause (switch_at="zero-turn"), an unstructured team prior, and 125 ms for an action once asked.
Its thinking ahead was never used: 697 of its 707 actions were searched from nothing, a median 54 of 96 rounds.
Each arm here is that bot, with our own code (none of that project's code; its other changes to the bot's
choices are left out), playing the trial's team against PvPoke's top teams:

  live    125 ms once asked, no thinking ahead: as it ran
  ponder  the same, thinking through every wait of the arena's real time (experiments.real_time.play_paced)
  full    no clock: every decision gets all 96 rounds

The opponent is the regular bot (pomcp-list-both-all:z_switch=2) at 96 rollouts, untimed. Each (team, seed)
is played by every arm with the same seed, so arms compare battle by battle. Rows go to
data/local/ponder_ablation/; a run picks up where the file ends.

    python3 -m experiments.ponder_ablation --seeds 2 --workers 8
    python3 -m experiments.ponder_ablation --report
"""
from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import statistics
import time
from pathlib import Path

from experiments.arena import LISTED_SHARE
from experiments.real_time import Clocked, play_paced, summary
from mango_pomdp.gamedata import use
from mango_pomdp.match import make_player
from mango_pomdp.realtime import RealTime
from mango_pomdp.team_prior import TeamPrior

FORMAT = "mega_great_league"   # the trial's league (the bridge loaded great_league, which has no team list)
TRIAL_TEAM = (("clodsire", "POISON_STING", ("STONE_EDGE", "EARTHQUAKE")),
              ("rillaboom", "SCRATCH", ("EARTH_POWER", "DRUM_BEATING")),
              ("clefable", "FAIRY_WIND", ("MOONBLAST", "MYSTICAL_FIRE")))
ARMS = {"live": 0.125, "ponder": 0.125, "full": None}   # react: seconds an action may take once asked
FOE = "pomcp-list-both-all:z_switch=2"
OUT = Path(__file__).resolve().parent.parent / "data" / "local" / "ponder_ablation" / "rows.jsonl"


class NoPonder:
    """The bot without thinking ahead: play_paced only ponders a player that has `ponder`."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        if name == "ponder":
            raise AttributeError(name)
        return getattr(self.inner, name)


def trial_bot(gd, seed: int, react: float | None) -> RealTime:
    """pomcp-rt with the phone bridge's settings."""
    return RealTime(gd, TeamPrior(gd, structured=False), rollouts=96, particles=48, depth=4, z_switch=2.0,
                    styles=("mirror",), mirror_eps=0.2, all_decisions=True, switch_at="zero-turn",
                    react=react, seed=seed, name="trial")


def play_one(task) -> dict:
    team, seed, arm = task
    gd = use(FORMAT)
    listed = [t for t in gd.teams if t.source == "pvpoke"]
    bot = trial_bot(gd, seed, ARMS[arm])
    foe = make_player(FOE, gd, TeamPrior(gd, top_n=len(gd.ranked)), seed + 1, rollouts=96,
                      teams=[t for t in listed if t is not listed[team]], listed_share=LISTED_SHARE)
    players = [Clocked(bot if arm == "ponder" else NoPonder(bot)), Clocked(foe)]
    t0 = time.perf_counter()
    b = play_paced(gd, [list(TRIAL_TEAM), listed[team].spec], players, seed)
    acts = [x for x in bot.asked if x[0] == "act" and x[2] is not None]
    rounds = sorted(x[2] for x in acts)
    return {"team": team, "seed": seed, "arm": arm, "result": b.reward(0), "turns": b.turn,
            "secs": round(time.perf_counter() - t0, 1), "bot_took": summary(players[0].took),
            "acts": len(acts), "ready": sum(1 for x in acts if x[1]), "full": sum(1 for r in rounds if r >= 96),
            "rounds_median": statistics.median(rounds) if rounds else None}


def report(path: Path) -> None:
    rows = [json.loads(line) for line in path.open()]
    by = {}
    for r in rows:
        by.setdefault((r["team"], r["seed"]), {})[r["arm"]] = r
    print(f"{len(rows)} battles in {path}")
    for arm in ARMS:
        rs = [r for r in rows if r["arm"] == arm]
        if not rs:
            continue
        acts = sum(r["acts"] for r in rs)
        wins = sum(r["result"] == 1 for r in rs)
        ties = sum(r["result"] == 0 for r in rs)
        med = statistics.median(r["rounds_median"] for r in rs if r["rounds_median"] is not None)
        print(f"  {arm:7} {len(rs):4} battles  win {wins / len(rs):.1%} (ties {ties})  actions searched {acts},"
              f" full 96 rounds {sum(r['full'] for r in rs) / acts:.0%}, rounds ready when asked"
              f" {sum(r['ready'] for r in rs) / acts:.0%}, median rounds per battle {med}")
    for a, b in (("ponder", "live"), ("full", "live"), ("full", "ponder")):
        d = [(m[a]["result"] == 1) - (m[b]["result"] == 1) for m in by.values() if a in m and b in m]
        if len(d) > 1:
            se = statistics.stdev(d) / math.sqrt(len(d))
            print(f"  {a} - {b}: {statistics.mean(d) * 100:+.1f} ± {1.96 * se * 100:.1f} points of win rate"
                  f" (95%, {len(d)} paired battles)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=2, help="seeds per opponent team")
    ap.add_argument("--teams", type=int, default=0, help="the first this many of PvPoke's top teams (0: all)")
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--workers", type=int, default=max(1, mp.cpu_count() - 2))
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()
    if args.report:
        report(args.out)
        return
    n = sum(t.source == "pvpoke" for t in use(FORMAT).teams)
    teams = range(args.teams or n)
    done = set()
    if args.out.exists():
        done = {(r["team"], r["seed"], r["arm"]) for r in map(json.loads, args.out.open())}
    # Arms interleaved, so a stopped run leaves complete pairs behind.
    tasks = [(t, 1000 + s, arm) for s in range(args.seeds) for t in teams for arm in args.arms.split(",")
             if (t, 1000 + s, arm) not in done]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    print(f"{len(tasks)} battles to play, {args.workers} at a time", flush=True)
    with mp.Pool(args.workers) as pool, args.out.open("a") as f:
        for row in pool.imap_unordered(play_one, tasks):
            f.write(json.dumps(row) + "\n")
            f.flush()
            print(json.dumps(row), flush=True)
    report(args.out)


if __name__ == "__main__":
    main()
