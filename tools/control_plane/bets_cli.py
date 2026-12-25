"""siso-bets: check which repos really use Bedrock.

The bet ranker, claim queue and flywheel ledger (rank, claim, record, status, view, promote, ingest; bets.py) were
retired on 15 Dec 2026: their compounding multipliers were unmeasured products (2.08M x), not receipts. Measured
wins live in the Leverage Atlas (siso-leverage); work claims go through siso-lease-plane."""
import argparse
import json
import sys

from . import bedrock_adoption as BA

RETIRED = {"rank", "claim", "record", "status", "view", "promote", "ingest"}


def build_parser():
    p = argparse.ArgumentParser(prog="siso-bets", description=__doc__)
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)
    ac = sub.add_parser("adoption-check", help="verify Bedrock source -> release -> installed -> consumer adoption + stale control")
    ac.add_argument("--root", help="home directory root override (default: ~)")
    ac.add_argument("--capabilities", help="capabilities.json path override")
    ac.add_argument("--cohorts-file", help="optional anonymized cohorts JSON file (0 client data)")
    ac.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="machine-readable JSON output")
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if any(a in RETIRED for a in argv[:2]):
        print("siso-bets: the bet ranker is retired (unmeasured multipliers); use siso-leverage next and "
              "siso-lease-plane claim", file=sys.stderr)
        return 2
    a = build_parser().parse_args(argv)
    cohorts = None
    if a.cohorts_file:
        with open(a.cohorts_file, encoding="utf-8") as f:
            raw_c = json.load(f)
        cohorts = raw_c if isinstance(raw_c, list) else raw_c.get("cohorts")
    res = BA.check_bedrock_adoption(root=a.root, capabilities_path=a.capabilities, cohorts=cohorts)
    print(json.dumps(res, indent=2) if a.json else BA.fmt_adoption(res))
    return 0 if res["stale_control"]["passed"] else 1
