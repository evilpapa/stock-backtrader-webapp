"""Compare the two D06 reports. This runs with just the host Python standard library."""
import json
import math
import sys
from pathlib import Path


def compare(x86, arm):
    for report, machine in ((x86, "x86_64"), (arm, "aarch64")):
        checks = report["platform_checks"]
        if report["arch"] != machine or not (checks["debian_13"] and checks["python_312"]):
            raise ValueError(f"unexpected environment for {machine}: {checks}")
        if checks["arm64"] != (machine == "aarch64"):
            raise ValueError(f"D05 detected the wrong architecture for {machine}")
    for key in ("python", "versions", "ranking", "boundary", "orders"):
        if x86[key] != arm[key]:
            raise ValueError(f"{key} mismatch")
    for key in ("scores", "weights"):
        if x86[key].keys() != arm[key].keys():
            raise ValueError(f"{key} symbols differ")
        delta = [abs(v - arm[key][code]) for code, v in x86[key].items()]
        if not all(math.isfinite(d) and d <= 1e-10 for d in delta):
            raise ValueError(f"{key} outside absolute tolerance 1e-10")
        print(f"{key} max absolute difference: {max(delta)}")


if __name__ == "__main__":
    reports = [json.loads(Path(p).read_text()) for p in sys.argv[1:]]
    reports[0].pop("fixture")
    for report in reports:
        print(json.dumps(report, indent=2))
    compare(*reports)
    print("Docker replay matched. Mac VM acceptance is still pending.")
