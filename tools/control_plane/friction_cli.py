"""CLI for siso-friction."""
import argparse
import json

from . import friction as F


def main(argv=None):
    p = argparse.ArgumentParser(prog="siso-friction", description=F.__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="ranked friction sinks, aggregate numbers only")
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--top", type=int, default=5)
    r.add_argument("--json", action="store_true")
    r.add_argument("--t3-db", help="T3 SQLite (default: auto-locate ~/.t3/userdata/*.sqlite), opened read-only")
    r.add_argument("--sessions-dir", action="append", help="Codex/Claude session dir (repeatable)")
    r.add_argument("--corrections", action="append", help="corrections.jsonl (repeatable)")
    a = p.parse_args(argv)
    rep = F.report(a.days, a.top, a.t3_db, a.sessions_dir, a.corrections)
    print(json.dumps(rep, indent=2) if a.json else F.render(rep))
    return 0
