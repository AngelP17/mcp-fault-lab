"""Write the dated, exact-version record for one fault-lab run."""
import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fault_lab.publish import render_versions


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--lock", type=Path, help="baseline lockfile; its digest must match the report")
    args = parser.parse_args()
    meta = json.loads(args.report.read_text())["meta"]
    digest = hashlib.sha256(args.lock.read_bytes()).hexdigest() if args.lock else meta.get("lock_sha256")
    args.out.write_text(render_versions(meta, digest))
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
