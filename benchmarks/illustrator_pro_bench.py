"""Run the 25 public IllustratorProBench tasks on disposable local fixtures."""

from __future__ import annotations

import argparse
import json
import math
import platform
import sys
import tempfile
import time
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

from pypdfium2 import PDFIUM_INFO

# Support direct script execution as well as python -m benchmarks.illustrator_pro_bench.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks.cases import DESIGN_AND_DELIVERY
from benchmarks.production_cases import PRODUCTION
from benchmarks.verifier_challenges import challenge_metrics, run_challenges


CASES = DESIGN_AND_DELIVERY + PRODUCTION
DENOMINATOR = 25


def failure_upper_bound(failures: int, total: int) -> float:
    """Exact one-sided 95% binomial upper limit for a failure probability."""
    if failures == total:
        return 1.0
    if failures == 0:
        return 1 - 0.05 ** (1 / total)
    low, high = 0.0, 1.0
    for _ in range(64):
        p = (low + high) / 2
        cumulative = sum(math.comb(total, k) * p**k * (1 - p)**(total - k) for k in range(failures + 1))
        if cumulative > 0.05:
            low = p
        else:
            high = p
    return high


def latency_summary(rows):
    elapsed = sorted(row["elapsed_ms"] for row in rows)
    return {"n": len(elapsed), "p50_ms": elapsed[math.ceil(0.50 * len(elapsed)) - 1],
            "p95_ms": elapsed[math.ceil(0.95 * len(elapsed)) - 1], "method": "nearest_rank"}


def run_case(case, root):
    root.mkdir()
    start = time.perf_counter()
    cpu = time.process_time()
    try:
        observations = case.run(root)
    except Exception as error:
        outcome = {"first_passed": False, "passed": False,
                   "error": {"type": type(error).__name__, "message": str(error)}}
    else:
        outcome = {"first_passed": "recovery" not in observations, "passed": True, "observations": observations}
    return {"id": case.id, "domain": case.domain, "task": case.task, "evidence_mode": case.mode,
            "allowed_boundary": case.boundary, "elapsed_ms": (time.perf_counter() - start) * 1000,
            "parent_cpu_ms": (time.process_time() - cpu) * 1000, **outcome}


def score(passed):
    return {"passed": passed, "total": DENOMINATOR, "score": f"{passed}/{DENOMINATOR}",
            "pass_rate": passed / DENOMINATOR}


def run_benchmark():
    if [case.id for case in CASES] != [f"P{index:02d}" for index in range(1, DENOMINATOR + 1)]:
        raise RuntimeError("The public P01–P25 denominator changed")
    start, cpu = time.perf_counter(), time.process_time()
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with tempfile.TemporaryDirectory(prefix="illustrator-pro-bench-") as directory:
        root = Path(directory)
        rows = [run_case(case, root / case.id) for case in CASES]
        challenge_root = root / "verifiers"
        challenge_root.mkdir()
        challenge_start = time.perf_counter()
        try:
            trials = run_challenges(challenge_root)
            verifier_checks = challenge_metrics(trials) | {"trials": trials}
        except Exception as error:
            verifier_checks = {"passed": False, "error": {"type": type(error).__name__, "message": str(error)}}
        verifier_checks["elapsed_ms"] = (time.perf_counter() - challenge_start) * 1000

    first = sum(row["first_passed"] for row in rows)
    final = sum(row["passed"] for row in rows)
    evidence_modes = {mode: sum(case.mode == mode for case in CASES) for mode in ("offline", "simulated")}
    wal = [row.get("observations", {}).get("wal") for row in rows if row["id"] in ("P21", "P22")]
    observed_wal = [receipt for receipt in wal if receipt is not None]
    wal_complete = len(observed_wal) == len(wal)
    return {
        "benchmark": "IllustratorProBench/v1", "started_at_utc": started_at,
        "environment": {"platform": platform.system(), "architecture": platform.machine(),
                        "python": platform.python_version(),
                        "dependencies": {name: version(name) for name in ("mcp", "pypdf", "pypdfium2", "pillow", "lxml")},
                        "pdfium": str(PDFIUM_INFO),
                        "illustrator_native_cases": 0, "illustrator_process_started": False},
        "first_attempt": score(first), "after_recovery": score(final), "recovered_cases": final - first,
        "task_latency": latency_summary(rows),
        "latency_by_evidence_mode": {
            mode: latency_summary([row for row in rows if row["evidence_mode"] == mode]) for mode in evidence_modes
        },
        "cost": {"end_to_end_wall_ms": (time.perf_counter() - start) * 1000,
                 "parent_python_cpu_ms": (time.process_time() - cpu) * 1000, "model_api_requests": 0,
                 "model_tokens": 0, "monetary_cost_measured": False},
        "evidence_modes": evidence_modes | {"native_illustrator": 0},
        "final_failure_probability_upper_bound": {
            "level": 0.95, "method": "exact_one_sided_clopper_pearson", "failed": DENOMINATOR - final,
            "total": DENOMINATOR, "upper": failure_upper_bound(DENOMINATOR - final, DENOMINATOR),
            "assumption": "Independent binomial trials. The fixed work orders are a coverage suite.",
        },
        "wal_integrity": {"scenarios_verified": len(observed_wal), "scenarios_expected": len(wal),
                          "checked_records": sum(receipt["checked_records"] for receipt in observed_wal),
                          "corrupt_or_missing_records": sum(r["corrupt_or_missing_records"] for r in observed_wal)
                          if wal_complete else None},
        "verifier_challenges": verifier_checks,
        "cases": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Write the complete report to a new JSON file.")
    args = parser.parse_args()
    try:
        output = args.output.open("x", encoding="utf-8", newline="\n")
    except OSError as error:
        parser.exit(2, f"Could not create benchmark output: {error}\n")
    with output:
        report = run_benchmark()
        json.dump(report, output, indent=2, ensure_ascii=False, allow_nan=False)
        output.write("\n")
    failures = [row["id"] for row in report["cases"] if not row["passed"]]
    score = report["after_recovery"]["score"]
    print(f"IllustratorProBench {report['first_attempt']['score']} first attempt, {score} after recovery")
    print(f"Verifier challenges {'passed' if report['verifier_challenges']['passed'] else 'failed'}")
    if failures:
        print("Failed tasks: " + ", ".join(failures))
    print(f"Report: {args.output.resolve()}")
    return int(bool(failures) or not report["verifier_challenges"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
