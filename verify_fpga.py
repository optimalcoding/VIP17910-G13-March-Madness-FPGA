"""Validate the existing reference model and UART host, and save comparisons.
Place this file beside march_madness_fpga.py in sw/.
"""
import argparse
import csv
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from march_madness_fpga import (
    DEFAULT_MEM_DIR, Basys3UARTClient, HardwarePRNG16, ProbabilityLUT,
    RTLReferenceSimulator, VirtualBasys3Board, load_bracket_file,
    load_season_data,
)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_counts(counts, status, requested):
    if len(counts) != 64:
        raise ValueError(f"Expected 64 counters, received {len(counts)}")
    if any(type(v) is not int or not 0 <= v <= 0xFFFFFFFF for v in counts):
        raise ValueError("Counters must be unsigned 32-bit integers")
    if status["sim_busy"] or not status["results_valid"]:
        raise ValueError(f"Results are not complete: {status}")
    if status["total_simulations"] != requested:
        raise ValueError("Completed count differs from requested count")
    if sum(counts) != requested:
        raise ValueError(f"Counter sum {sum(counts)} differs from {requested}")


def self_test(sim):
    # The virtual board shares the model. This tests protocol and validation
    # software, while physical FPGA agreement is checked separately.
    board = VirtualBasys3Board(sim)
    client = Basys3UARTClient(virtual_board=board)
    client.connect()
    seed = HardwarePRNG16.RESET_SEED
    try:
        for n in (0, 1, 10):
            expected = sim.run_simulations(list(range(64)), n, seed=seed)
            counts, status, _ = client.run_full_job(list(range(64)), n)
            validate_counts(counts, status, n)
            if counts != expected["win_counts"]:
                raise ValueError(f"Virtual-board mismatch for {n} tournaments")
            seed = expected["final_prng_state"]
            print(f"[PASS] {n} tournaments: counts, totals and continuous PRNG state")
        bad = [0] * 64
        status = {"sim_busy": False, "results_valid": True, "total_simulations": 1}
        try:
            validate_counts(bad, status, 1)
        except ValueError:
            print("[PASS] Invalid counter sum rejected")
        else:
            raise AssertionError("Invalid counter sum accepted")
        status["total_simulations"] = 2
        bad[0] = 1
        try:
            validate_counts(bad, status, 1)
        except ValueError:
            print("[PASS] Incorrect completed count rejected")
        else:
            raise AssertionError("Incorrect completed count accepted")
    finally:
        client.close()
    print("OFFLINE VERIFICATION PASSED (virtual board)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mem-dir", type=Path, default=DEFAULT_MEM_DIR)
    parser.add_argument("--season", type=int, default=2025)
    parser.add_argument("--sims", type=int, default=10)
    parser.add_argument("--bracket-file", type=Path)
    parser.add_argument("--uart-port")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--out-dir", type=Path, default=Path("results/verification"))
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.sims <= 0xFFFFFFFF:
        parser.error("--sims must be between 0 and 4294967295")
    mem_file = args.mem_dir / f"teams_{args.season}.mem"
    prob_file = args.mem_dir / "probability.mem"
    # Require actual inputs, avoiding ProbabilityLUT's generated-table fallback.
    if not mem_file.is_file() or not prob_file.is_file():
        parser.error("Both the team .mem file and probability.mem must exist")
    teams, _ = load_season_data(args.mem_dir, args.season)
    sim = RTLReferenceSimulator(teams, ProbabilityLUT(prob_file))
    if args.self_test:
        self_test(sim)
        return 0
    bracket = load_bracket_file(args.bracket_file)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    metadata = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "physical_fpga" if args.uart_port else "reference_only",
        "season": args.season, "requested_simulations": args.sims,
        "team_mem_sha256": sha256(mem_file),
        "probability_mem_sha256": sha256(prob_file),
        "bracket_order": bracket,
        "bracket_sha256": hashlib.sha256(bytes(bracket)).hexdigest(),
        "bracket_source": str(args.bracket_file) if args.bracket_file else "synthetic_sequential_ids",
        "initial_prng_state": "0xACE1",
        "board_data_version": "not readable through current UART protocol",
        "status": "running",
    }
    client = None
    try:
        expected = sim.run_simulations(bracket, args.sims)
        metadata["python_compute_s"] = expected["cpu_time_s"]
        metadata["final_prng_state"] = f"0x{expected['final_prng_state']:04X}"
        counts = None
        if args.uart_port:
            client = Basys3UARTClient(port=args.uart_port, baudrate=args.baud)
            client.connect()
            initial = client.get_status()
            metadata["initial_board_status"] = initial
            if (initial["sim_busy"] or initial["bracket_loaded"]
                    or initial["results_valid"] or initial["total_simulations"] != 0):
                raise ValueError("Press BTNC to reset the FPGA, then rerun this fresh-state comparison")
            metadata["prng_state_basis"] = "fresh reset status; user must confirm board reset and loaded data version"
            begin = time.perf_counter()
            counts, status, start_to_status_s = client.run_full_job(bracket, args.sims)
            metadata["host_job_wall_s"] = time.perf_counter() - begin
            metadata["start_to_completion_observed_s"] = start_to_status_s
            metadata["final_board_status"] = status
            # Save raw received counters before validating, for failure diagnosis.
            metadata["received_counts"] = counts
            validate_counts(counts, status, args.sims)
        rows = []
        for tid in range(64):
            exp = expected["win_counts"][tid]
            actual = counts[tid] if counts is not None else None
            rows.append({
                "season": args.season, "team_id": tid,
                "team_name": teams[tid].team_name,
                "reference_count": exp,
                "reference_probability": exp / args.sims if args.sims else 0.0,
                "fpga_count": actual,
                "difference": actual - exp if actual is not None else None,
                "match": actual == exp if actual is not None else None,
            })
        with (args.out_dir / "comparison.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        if counts is None:
            metadata["status"] = "reference_generated"
            print("REFERENCE GENERATED; physical FPGA comparison pending")
        else:
            mismatch = [r for r in rows if not r["match"]]
            metadata["mismatched_teams"] = len(mismatch)
            if mismatch:
                metadata["status"] = "mismatch"
                for row in mismatch:
                    print(f"[FAIL] Team {row['team_id']}: expected {row['reference_count']}, received {row['fpga_count']}")
                return 1
            metadata["status"] = "matched"
            print(f"[PASS] All 64 FPGA counters match Python; total = {args.sims}")
        return 0
    except Exception as exc:
        metadata["status"] = "error"
        metadata["error"] = str(exc)
        print(f"[FAIL] {exc}")
        return 1
    finally:
        try:
            if client is not None:
                client.close()
        finally:
            metadata["finished_utc"] = datetime.now(timezone.utc).isoformat()
            (args.out_dir / "run_metadata.json").write_text(
                json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
