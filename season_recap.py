"""
The Daily Mission Planner - Season in Review.

Usage (from the project folder, with (.venv) active):
    python season_recap.py            # write the recap now
    python season_recap.py force      # re-write it if it already exists
    python season_recap.py --if-final 17
        # only if week 17 is the last week of the fantasy season
        # (run_weekly.py uses this after each weekly issue)

Pulls every week of the season from ESPN, works out each team's highs and
lows (Team MVP, best signing, worst drop, draft steal and bust, season high,
rock bottom, heartbreaker, bench points), has Claude write it up, and
publishes docs/season-<year>.html.
"""

import json
import os
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import anthropic
from dotenv import load_dotenv
from espn_api.football import League

from find_storylines import best_possible_score, biggest_bench_mistake
from make_html import TEMPLATE, build_index
from pull_week import owner_name
from write_paper import STYLE, write_piece

import markdown

STARTER_EXCLUDE = {"BE", "IR"}
ADD_ACTIONS = ("FA ADDED", "WAIVER ADDED", "TRADE_RECEIVED")

TEAM_TASK = """Write the Season in Review section for ONE team, "{team}", in this exact \
Markdown format:

### {team}: <punchy headline for their whole season>
#### Final: <finish and record> · Season Grade: <letter grade A+ to F>

<2-3 short paragraphs telling the story of their season from the weekly results: \
how it started, the turning point, how it ended.>

- **Team MVP:** <player and his started points for this team>
- **Best Signing:** <best in-season pickup or trade acquisition, and what he gave them>
- **Worst Drop:** <the player they cut who did the most damage afterward>
- **Draft Steal:** <best value pick from the later rounds>
- **Draft Bust:** <early pick who let them down>
- **Season High:** <best week>
- **Rock Bottom:** <worst week>
- **Heartbreaker:** <highest score in a loss>
- **Points Left on the Bench:** <season total, plus the single worst lineup call>

**Offseason Outlook:** <one line of trash talk about next year>

The champion gets glorified, last place gets roasted hardest, and everyone in between \
gets what their season earned. If a stat is null, write "None worth mentioning" with a \
jab; never invent one. Use the exact team name "{team}"."""

LEAGUE_TASK = """The team-by-team sections are already written. Write the REST of the \
Season in Review issue in this exact Markdown format:

# The Daily Mission Planner
*<league name> · <season> SEASON IN REVIEW · <one-line teaser>*

## Your Champion
<crown the champion: their season, their playoff run, the title game. If the \
champion is unknown in the data, say the title is still being decided.>

## League Awards
<one line each, each with a jab: MVP of the Year, Signing of the Year, Drop of the \
Year, Bench Blunder of the Year, Highest Single-Week Score, Lowest Single-Week Score, \
Unluckiest Team (most points against), Waiver Wire King, The Sacko (last place)>

## Final Standings
<Markdown table: Rk | Team | Record | PF | PA, every team, in final order>

===TEAMS===

---
*<one-line sign-off until next season>*

Put ===TEAMS=== on its own line exactly where shown."""


def connect():
    load_dotenv()
    return League(
        league_id=int(os.environ["LEAGUE_ID"]),
        year=int(os.environ["SEASON"]),
        espn_s2=os.environ["ESPN_S2"],
        swid=os.environ["SWID"],
    )


def final_week_of(league):
    """Last scoring week of the fantasy season (the championship week)."""
    return max(max(v) for v in league.settings.matchup_periods.values())


def all_transactions(league):
    """Every add, drop and trade of the season, oldest first."""
    rows, offset = [], 0
    while offset < 2000:
        batch = league.recent_activity(size=25, offset=offset)
        if not batch:
            break
        for act in batch:
            for entry in act.actions:
                team, action, player = entry[0], entry[1], entry[2]
                rows.append({
                    "timestamp": act.date,
                    "team": getattr(team, "team_name", None),
                    "action": action,
                    "player": getattr(player, "name", str(player)),
                    "player_id": getattr(player, "playerId", None),
                })
        if len(batch) < 25:
            break
        offset += 25
    return sorted(rows, key=lambda r: r["timestamp"])


def collect(league, final_week):
    teams = {t.team_name: t for t in league.teams}
    started = defaultdict(lambda: defaultdict(float))   # team -> player id -> pts
    names = {}                                          # player id -> name/pos
    results = defaultdict(list)                         # team -> weekly results
    bench = defaultdict(lambda: {"total": 0.0, "worst": None})
    week_end = {}

    for week in range(1, final_week + 1):
        print(f"  Reading week {week}...", flush=True)
        for box in league.box_scores(week=week):
            sides = [(box.home_team, box.home_score, box.home_lineup),
                     (box.away_team, box.away_score, box.away_lineup)]
            if not all(hasattr(t, "team_name") for t, _, _ in sides):
                continue  # playoff bye
            for p in box.home_lineup + box.away_lineup:
                if getattr(p, "game_date", None):
                    week_end[week] = max(week_end.get(week, p.game_date), p.game_date)
            for i, (team, score, lineup) in enumerate(sides):
                opp, opp_score = sides[1 - i][0], sides[1 - i][1]
                rows = []
                for p in lineup:
                    starter = p.slot_position not in STARTER_EXCLUDE
                    pts = round(p.points or 0, 2)
                    names[p.playerId] = f"{p.name} ({p.position})"
                    if starter:
                        started[team.team_name][p.playerId] += pts
                    rows.append({"name": p.name, "position": p.position,
                                 "slot": p.slot_position, "points": pts,
                                 "starter": starter})
                left = round(best_possible_score(rows) - score, 2)
                b = bench[team.team_name]
                b["total"] = round(b["total"] + max(left, 0), 2)
                mistake = biggest_bench_mistake(rows)
                if mistake and (b["worst"] is None or mistake["gain"] > b["worst"]["gain"]):
                    b["worst"] = {**mistake, "week": week}
                results[team.team_name].append({
                    "week": week, "opponent": opp.team_name,
                    "score": round(score, 2), "opponent_score": round(opp_score, 2),
                    "won": score > opp_score, "game_type": box.matchup_type,
                })
    return teams, started, names, results, bench, week_end


def streak(results, won):
    best = cur = 0
    for r in results:
        cur = cur + 1 if r["won"] == won else 0
        best = max(best, cur)
    return best


def week_of(timestamp, week_end):
    when = datetime.fromtimestamp(timestamp / 1000)
    later = [w for w, end in week_end.items() if end >= when]
    return min(later) if later else max(week_end, default=1) + 1


def build_season(league, final_week):
    teams, started, names, results, bench, week_end = collect(league, final_week)

    print("  Reading transactions and the draft...", flush=True)
    moves = all_transactions(league)

    # Points every dropped player scored after he was cut
    dropped_ids = sorted({m["player_id"] for m in moves
                          if m["action"] == "DROPPED" and m["player_id"]})
    weekly_points = {}
    for i in range(0, len(dropped_ids), 50):
        found = league.player_info(playerId=dropped_ids[i:i + 50]) or []
        for pl in (found if isinstance(found, list) else [found]):
            weekly_points[pl.playerId] = {w: s.get("points", 0)
                                          for w, s in pl.stats.items()
                                          if isinstance(w, int) and w > 0}

    def pts_name(team, pid):
        return {"player": names.get(pid, str(pid)),
                "started_points_for_team": round(started[team].get(pid, 0), 2)}

    season = {}
    for name, t in teams.items():
        res = results[name]
        wins = [r for r in res if r["won"]]
        losses = [r for r in res if not r["won"]]
        team_started = started[name]

        mvp = (pts_name(name, max(team_started, key=team_started.get))
               if team_started else None)

        acquired = {m["player_id"] for m in moves
                    if m["team"] == name and m["action"] in ADD_ACTIONS and m["player_id"]}
        best_signing = None
        if acquired:
            pid = max(acquired, key=lambda p: team_started.get(p, 0))
            if team_started.get(pid, 0) > 0:
                best_signing = pts_name(name, pid)

        worst_drop = None
        for m in moves:
            if m["team"] != name or m["action"] != "DROPPED" or not m["player_id"]:
                continue
            dw = week_of(m["timestamp"], week_end)
            after = round(sum(p for w, p in weekly_points.get(m["player_id"], {}).items()
                              if dw <= w <= final_week), 2)
            if worst_drop is None or after > worst_drop["points_after_drop"]:
                later = [x["team"] for x in moves
                         if x["player_id"] == m["player_id"] and x["action"] in ADD_ACTIONS
                         and x["timestamp"] > m["timestamp"] and x["team"] != name]
                worst_drop = {"player": m["player"], "dropped_before_week": dw,
                              "points_after_drop": after,
                              "picked_up_by": later[0] if later else None}

        picks = [p for p in (league.draft or [])
                 if getattr(p.team, "team_name", None) == name]
        steal = bust = None
        late = [p for p in picks if p.round_num >= 5]
        early = [p for p in picks if p.round_num <= 3]
        if late:
            p = max(late, key=lambda p: team_started.get(p.playerId, 0))
            if team_started.get(p.playerId, 0) > 0:
                steal = {"player": p.playerName, "round": p.round_num,
                         "started_points_for_team": round(team_started.get(p.playerId, 0), 2)}
        if early:
            p = min(early, key=lambda p: team_started.get(p.playerId, 0))
            bust = {"player": p.playerName, "round": p.round_num,
                    "started_points_for_team": round(team_started.get(p.playerId, 0), 2)}

        top3 = sorted(team_started, key=team_started.get, reverse=True)[:3]
        season[name] = {
            "owner": owner_name(t),
            "final_finish": t.final_standing or None,
            "regular_season_seed": t.standing,
            "record": f"{t.wins}-{t.losses}" + (f"-{t.ties}" if t.ties else ""),
            "points_for": round(t.points_for, 2),
            "points_against": round(t.points_against, 2),
            "moves": t.acquisitions,
            "weekly_results": res,
            "longest_win_streak": streak(res, True),
            "longest_losing_streak": streak(res, False),
            "team_mvp": mvp,
            "top_contributors": [pts_name(name, p) for p in top3],
            "best_signing": best_signing,
            "worst_drop": worst_drop,
            "draft_steal": steal,
            "draft_bust": bust,
            "season_high": max(res, key=lambda r: r["score"]) if res else None,
            "rock_bottom": min(res, key=lambda r: r["score"]) if res else None,
            "heartbreaker": max(losses, key=lambda r: r["score"]) if losses else None,
            "luckiest_win": min(wins, key=lambda r: r["score"]) if wins else None,
            "bench_points_left": bench[name]["total"],
            "worst_lineup_call": bench[name]["worst"],
        }
    return season


def league_awards(season):
    def best(key, field, reverse=True):
        rows = [(n, s[key]) for n, s in season.items() if s.get(key)]
        rows.sort(key=lambda x: x[1][field], reverse=reverse)
        return {"team": rows[0][0], **rows[0][1]} if rows else None

    all_weeks = [(n, r) for n, s in season.items() for r in s["weekly_results"]]
    hi = max(all_weeks, key=lambda x: x[1]["score"], default=None)
    lo = min(all_weeks, key=lambda x: x[1]["score"], default=None)
    finishes = {n: s["final_finish"] for n, s in season.items() if s["final_finish"]}
    return {
        "champion": min(finishes, key=finishes.get) if finishes else None,
        "runner_up": next((n for n, f in finishes.items() if f == 2), None),
        "sacko_last_place": max(finishes, key=finishes.get) if finishes else None,
        "mvp_of_the_year": best("team_mvp", "started_points_for_team"),
        "signing_of_the_year": best("best_signing", "started_points_for_team"),
        "drop_of_the_year": best("worst_drop", "points_after_drop"),
        "bench_blunder_of_the_year": best("worst_lineup_call", "gain"),
        "highest_single_week": {"team": hi[0], **hi[1]} if hi else None,
        "lowest_single_week": {"team": lo[0], **lo[1]} if lo else None,
        "unluckiest_team": max(season, key=lambda n: season[n]["points_against"]),
        "waiver_wire_king": max(season, key=lambda n: season[n]["moves"] or 0),
    }


def main():
    args = sys.argv[1:]
    force = "force" in args
    league = connect()
    year = league.year
    final_week = final_week_of(league)

    if "--if-final" in args:
        week = int(args[args.index("--if-final") + 1])
        if week < final_week:
            return  # season isn't over yet; nothing to say
        print(f"\nWeek {week} was the final week. Writing the Season in Review.")

    out = Path("docs") / f"season-{year}.html"
    if out.exists() and not force:
        print(f"The {year} Season in Review is already published.")
        return

    season = build_season(league, final_week)
    awards = league_awards(season)
    Path("data").mkdir(exist_ok=True)
    Path("data", f"season_{year}.json").write_text(
        json.dumps({"teams": season, "awards": awards}, indent=2, default=str),
        encoding="utf-8")

    bible_path = Path("league_bible.md")
    bible = bible_path.read_text(encoding="utf-8") if bible_path.exists() else "(none)"
    client = anthropic.Anthropic()

    order = sorted(season, key=lambda n: (season[n]["final_finish"] or 99,
                                          season[n]["regular_season_seed"] or 99))
    try:
        sections = []
        for i, name in enumerate(order, 1):
            print(f"  Writing team {i} of {len(order)}: {name}", flush=True)
            data = {"season": year, "team": name, **season[name],
                    "league_champion": awards["champion"],
                    "league_last_place": awards["sacko_last_place"]}
            text, _ = write_piece(client, bible, data,
                                  TEAM_TASK.format(team=name), [name])
            sections.append(text)

        print("  Writing the champion, awards and standings", flush=True)
        standings = [{"rank": i, "team": n, "record": season[n]["record"],
                      "points_for": season[n]["points_for"],
                      "points_against": season[n]["points_against"]}
                     for i, n in enumerate(order, 1)]
        champ = awards["champion"]
        league_data = {"league_name": league.settings.name, "season": year,
                       "awards": awards, "final_standings": standings,
                       "champion_season": season.get(champ) if champ else None}
        top, _ = write_piece(client, bible, league_data, LEAGUE_TASK, ["===TEAMS==="])
    except RuntimeError as err:
        print(f"\nWARNING: the recap couldn't be finished ({err}). Nothing was published.")
        sys.exit(1)

    issue = top.replace("===TEAMS===",
                        "## Team by Team\n\n" + "\n\n---\n\n".join(sections), 1)
    Path("issues").mkdir(exist_ok=True)
    Path("issues", f"season_{year}.md").write_text(issue, encoding="utf-8")

    body = markdown.markdown(issue, extensions=["tables", "sane_lists"])
    page = TEMPLATE.format(week="__W__", body=body,
                           today=datetime.now().strftime("%A, %B %d, %Y"))
    page = page.replace("Week __W__ Edition", f"{year} Season in Review")
    page = page.replace("Week __W__", f"{year} Season in Review")
    Path("docs").mkdir(exist_ok=True)
    out.write_text(page, encoding="utf-8")
    build_index(Path("docs"))
    print(f"Published {out}")


if __name__ == "__main__":
    main()
