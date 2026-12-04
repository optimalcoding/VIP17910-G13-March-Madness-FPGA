"""Prepare historical NCAA brackets and internal-ID game results.
Place in sw/ and run from the repository root.
"""
import argparse
import csv
from collections import Counter
from pathlib import Path


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def prepare(data_dir, source_dir, seasons=None):
    seeds = read_csv(source_dir / "MNCAATourneySeeds.csv")
    slots = read_csv(source_dir / "MNCAATourneySlots.csv")
    results = read_csv(source_dir / "MNCAATourneyCompactResults.csv")
    available = sorted(int(p.stem.split("_")[1])
                       for p in (data_dir / "output").glob("teams_*_raw.csv"))
    supported = {int(r["Season"]) for r in seeds} & {int(r["Season"]) for r in slots}
    selected = seasons if seasons is not None else [s for s in available if s in supported]
    if not selected:
        raise ValueError("No seasons have both local team data and official bracket data")
    games_out, summaries = [], []
    for season in selected:
        teams = read_csv(data_dir / "output" / f"teams_{season}_raw.csv")
        if len(teams) != 64 or sorted(int(t["team_id"]) for t in teams) != list(range(64)):
            raise ValueError(f"{season}: expected exactly 64 unique internal IDs")
        if any(int(t["season"]) != season for t in teams):
            raise ValueError(f"{season}: inconsistent team season")
        by_ncaa = {int(t["ncaa_team_id"]): t for t in teams}
        if len(by_ncaa) != 64:
            raise ValueError(f"{season}: duplicate NCAA IDs")
        seed_rows = [r for r in seeds if int(r["Season"]) == season]
        slot_map = {r["Slot"]: r for r in slots if int(r["Season"]) == season}
        # Local team data already selects the actual First Four winners.
        # Collapse each First Four branch to the retained main-draw team.
        leaves = {}
        full_codes = {}
        for r in seed_rows:
            ncaa = int(r["TeamID"])
            if ncaa in by_ncaa:
                base = r["Seed"][:3]
                if base in leaves:
                    raise ValueError(f"{season}: two selected teams for seed {base}")
                leaves[base] = by_ncaa[ncaa]
                full_codes[ncaa] = r["Seed"]
        if len(leaves) != 64:
            raise ValueError(f"{season}: could not map all 64 selected teams to seeds")
        roots = [s for s in slot_map if s.startswith("R6")]
        if len(roots) != 1:
            raise ValueError(f"{season}: expected one championship slot")

        def expand(node, active=()):
            if node in active:
                raise ValueError(f"Cycle in tournament slots at {node}")
            if not node.startswith("R") and node[:3] in leaves:
                return [leaves[node[:3]]]
            if node not in slot_map:
                raise ValueError(f"{season}: unresolved slot or seed {node}")
            row = slot_map[node]
            return (expand(row["StrongSeed"], active + (node,))
                    + expand(row["WeakSeed"], active + (node,)))

        ordered = expand(roots[0])
        if len(ordered) != 64 or len({int(t["team_id"]) for t in ordered}) != 64:
            raise ValueError(f"{season}: bracket does not contain 64 unique teams")
        bracket = []
        for pos, t in enumerate(ordered):
            bracket.append({
                "season": season, "position": pos, "team_id": int(t["team_id"]),
                "ncaa_team_id": int(t["ncaa_team_id"]), "team_name": t["team_name"],
                "region": t["region"], "seed_rank": int(t["seed_rank"]),
                "seed_code": full_codes[int(t["ncaa_team_id"])],
            })
        # Validate every round against the official tree.
        structures = []
        for slot, r in slot_map.items():
            if not slot.startswith("R"):
                continue
            round_no = int(slot[1])
            ids = [int(t["team_id"]) for t in expand(slot)]
            positions = [next(i for i, t in enumerate(ordered)
                              if int(t["team_id"]) == tid) for tid in ids]
            start = min(positions)
            if len(ids) != (1 << round_no) or positions != list(range(start, start + len(ids))) or start % len(ids):
                raise ValueError(f"{season}: invalid bracket layout at {slot}")
            structures.append({"season": season, "round": round_no,
                               "game_index": start >> round_no, "official_slot": slot,
                               "source_a": r["StrongSeed"], "source_b": r["WeakSeed"]})
        structures.sort(key=lambda r: (r["round"], r["game_index"]))
        if Counter(r["round"] for r in structures) != Counter({1:32,2:16,3:8,4:4,5:2,6:1}):
            raise ValueError(f"{season}: unexpected round structure")
        positions = {int(t["ncaa_team_id"]): i for i,t in enumerate(ordered)}
        mapped, excluded = [], 0
        seen_games = set()
        for r in results:
            if int(r["Season"]) != season:
                continue
            winner, loser = int(r["WTeamID"]), int(r["LTeamID"])
            if winner not in by_ncaa or loser not in by_ncaa:
                excluded += 1
                continue
            pair = tuple(sorted((winner, loser)))
            if winner == loser or pair in seen_games:
                raise ValueError(f"{season}: invalid or duplicate matchup {pair}")
            seen_games.add(pair)
            round_no = (positions[winner] ^ positions[loser]).bit_length()
            mapped.append({
                "season": season, "round": round_no,
                "day_num": int(r["DayNum"]),
                "winner_team_id": int(by_ncaa[winner]["team_id"]),
                "loser_team_id": int(by_ncaa[loser]["team_id"]),
                "winner_ncaa_team_id": winner, "loser_ncaa_team_id": loser,
            })
        round_counts = Counter(r["round"] for r in mapped)
        if mapped:
            # In 2021 Oregon advanced past VCU without a played game.
            expected_games = 62 if season == 2021 else 63
            expected_rounds = {1:31 if season == 2021 else 32,2:16,3:8,4:4,5:2,6:1}
            if len(mapped) != expected_games or round_counts != Counter(expected_rounds):
                raise ValueError(f"{season}: incomplete or inconsistent results: {len(mapped)} games, rounds {dict(round_counts)}")
        mapped.sort(key=lambda r: (r["day_num"], r["winner_team_id"]))
        games_out.extend(mapped)
        write_csv(data_dir / "brackets" / f"bracket_{season}.csv", bracket, list(bracket[0]))
        write_csv(data_dir / "brackets" / f"structure_{season}.csv", structures, list(structures[0]))
        summaries.append({"season": season, "teams":64, "main_draw_slots":63,
                          "completed_games":len(mapped), "excluded_play_in_games":excluded,
                          "evaluation_status":"available" if mapped else "no_results_in_source"})
        print(f"{season}: bracket verified; {len(mapped)} completed main-draw games; {excluded} play-in games excluded")
    fields = ["season","round","day_num","winner_team_id","loser_team_id","winner_ncaa_team_id","loser_ncaa_team_id"]
    write_csv(data_dir / "output" / "historical_results.csv", games_out, fields)
    write_csv(data_dir / "output" / "historical_data_summary.csv", summaries, list(summaries[0]))
    print(f"Prepared {len(summaries)} brackets and {len(games_out)} completed games")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent.parent / "data")
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--seasons", type=int, nargs="+")
    args = parser.parse_args()
    prepare(args.data_dir, args.source_dir or args.data_dir / "source", args.seasons)


if __name__ == "__main__":
    main()
