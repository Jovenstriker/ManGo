"""The bot in your seat: how it does on the matchups you played against it in the arena.

For each game you played against a bot in the arena, the same bot plays your side against itself:
your team with your lead, against the team you faced, from the same battle seed and with the
arena's settings (its rollouts, and the 15% chance it gives a team of being on PvPoke's list).
Each matchup is played REPS times with fresh bot seeds, since the searches are random. Your score
against the bot next to its own on the same matchups says how you compare, with the matchups
taken out: a bot scores 0.5 against itself only on even matchups.

    cd POMDP
    python3 -m experiments.your_seat                 # play them (about 25 minutes for 22 games)
    python3 -m experiments.your_seat report          # the table again, from the saved run

Games go to data/local/results/your_seat.json (local only, like the arena's)."""
from __future__ import annotations

import json
import os
import random
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed

from experiments.arena import BATTLES, LISTED_SHARE, LOG
from experiments.round_robin import _cache, results_path

BOT = os.environ.get("BOT", "pomcp-list-both-all")
REPS = int(os.environ.get("REPS", 10))
OUT = "your_seat.json"
SCORE = {"you": 1.0, "them": 0.0}   # anything else is a tie


def game(job):
    """One game of the bot against itself from your seat in one arena battle."""
    bid, rep, teams, battle_seed, you, them, rollouts = job
    from experiments.top_teams import team_index
    from mango_pomdp import gamedata
    from mango_pomdp.battle import Battle
    from mango_pomdp.match import make_player
    from mango_pomdp.team_prior import TeamPrior, build_team
    if not _cache:
        gd = gamedata.use("mega_great_league")
        _cache.update(gd=gd, prior=TeamPrior(gd))
    gd, prior = _cache["gd"], _cache["prior"]
    rng = random.Random(f"{bid}-{rep}")
    own = [team_index(gd, you), team_index(gd, them)]
    players = []
    for side in (0, 1):   # each side's list prior leaves out its own team, as in the arena
        listed = [t for k, t in enumerate(gd.teams) if t.source == "pvpoke" and k != own[side]]
        players.append(make_player(BOT, gd, prior, rng.randrange(1 << 30), rollouts=rollouts, teams=listed,
                                   listed_share=LISTED_SHARE))
    b = Battle([build_team(gd, [(s, f, tuple(c)) for s, f, c in t]) for t in teams], seed=battle_seed)
    for side, p in enumerate(players):
        if hasattr(p, "start"):
            p.start(side)
    observers = [p for p in players if hasattr(p, "observe")]
    for o in observers:
        o.observe(b.log)
    b.play(players, observers)
    return {"battle": bid, "rep": rep, "score": {0: 1.0, -1: 0.5, 1: 0.0}[b.winner],
            "left": [s.remaining() for s in b.sides], "turns": b.turn}


def your_games() -> list[dict]:
    """Your finished arena games against BOT on listed teams (a team you built has no label)."""
    rows = [json.loads(line) for line in open(LOG) if line.strip()]
    return [r for r in rows if r["opponent"] == BOT and not r.get("forfeit") and not r.get("custom")]


def run() -> None:
    rows = your_games()
    jobs = []
    for r in rows:
        rec = json.load(open(BATTLES / r["battle"]))
        jobs += [(r["battle"], k, rec["teams"], rec["seed"], r["you"], r["them"], rec["rollouts"]) for k in range(REPS)]
    print(f"{len(rows)} of your games against {BOT}, {REPS} each: {len(jobs)} games", flush=True)
    out, t = [], time.time()
    with ProcessPoolExecutor(int(os.environ.get("WORKERS", os.cpu_count() or 8))) as pool:
        for n, f in enumerate(as_completed([pool.submit(game, j) for j in jobs]), 1):
            out.append(f.result())
            if n % 50 == 0:
                print(f"{n}/{len(jobs)} ({time.time() - t:.0f}s)", flush=True)
    json.dump({"bot": BOT, "reps": REPS, "games": out}, open(results_path(OUT), "w"))
    print(f"done in {time.time() - t:.0f}s -> {results_path(OUT)}")
    report()


def report() -> None:
    saved = json.load(open(results_path(OUT)))
    by = defaultdict(list)
    for g in saved["games"]:
        by[g["battle"]].append(g["score"])
    rows = [r for r in your_games() if r["battle"] in by]
    print(f"{'played':20} {'you':>4} {'them':>5}  you  bot in your seat")
    yours, bots = [], []
    for r in rows:
        s, b = SCORE.get(r["winner"], 0.5), sum(by[r["battle"]]) / len(by[r["battle"]])
        yours.append(s)
        bots.append(b)
        print(f"{r['time']:20} {r['you']:>4} {r['them']:>5}  {s:.1f}  {b:.2f}  ({sum(by[r['battle']]):g}/{len(by[r['battle']])})")
    n = len(rows)
    if n < 2:
        return
    d = [s - b for s, b in zip(yours, bots)]
    mean = sum(d) / n
    se = (sum((x - mean) ** 2 for x in d) / (n - 1) / n) ** 0.5
    won = [b for s, b in zip(yours, bots) if s == 1.0]
    lost = [b for s, b in zip(yours, bots) if s == 0.0]
    print(f"\nyou: {sum(yours):g}/{n} = {sum(yours) / n:.3f}")
    print(f"the bot in your seat: {sum(bots):.2f}/{n} = {sum(bots) / n:.3f}")
    print(f"you less the bot, paired by matchup: {mean:+.3f} ± {se:.3f}")
    if won and lost:
        print(f"the bot in your seat, on the matchups you won: {sum(won) / len(won):.2f}; "
              f"on the ones you lost: {sum(lost) / len(lost):.2f}")


if __name__ == "__main__":
    report() if sys.argv[1:] == ["report"] else run()
