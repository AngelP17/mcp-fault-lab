"""Fail when the baseline lock is incomplete or the environment drifted from it."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fault_lab.baseline_lock import environment_mismatches, parse_direct_requirements, parse_lock


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, default=ROOT / "requirements-baseline.lock")
    parser.add_argument("--direct", type=Path, default=ROOT / "requirements-baseline.txt")
    parser.add_argument("--env", action="store_true", help="also require the installed distributions to match the lock")
    args = parser.parse_args()
    pinned = parse_lock(args.lock.read_text())
    direct = parse_direct_requirements(args.direct.read_text())
    problems = []
    if set(direct) - set(pinned):
        problems.append(f"direct requirements missing from the lock: {sorted(set(direct) - set(pinned))}")
    for name, spec in direct.items():
        if name in pinned and not spec.contains(str(pinned[name]["version"])):
            problems.append(f"{name}=={pinned[name]['version']} does not satisfy {spec}")
    if args.env:
        problems.extend(environment_mismatches(pinned))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print(f"{len(pinned)} pinned distributions; direct requirements covered")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
