"""Post journals for history created before live posting existed. Re-runnable.

Usage: uv run python scripts/backfill_journals.py [--dry-run] [--as EMAIL]
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select

from app.accounting.posting import backfill
from app.auth.models import User
from app.auth.service import normalize_email
from app.db import get_db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="post, report, roll back")
    ap.add_argument("--as", dest="email", help="post as this user (default: admin)")
    args = ap.parse_args(argv)
    db = next(get_db())
    try:
        actor = None
        if args.email:
            actor = db.scalar(
                select(User).where(User.email == normalize_email(args.email))
            )
            if actor is None:
                print(f"No user {args.email}", file=sys.stderr)
                return 1
        report = backfill(db, actor, dry_run=args.dry_run)
    finally:
        db.close()
    print("DRY RUN (nothing written)" if args.dry_run else "Backfill complete")
    for label, counts in (("Posted", report.posted), ("Reversed", report.reversed)):
        print(f"{label}: {sum(counts.values())}")
        for src, n in sorted(counts.items()):
            print(f"  {src}: {n}")
    print(f"Skipped: {report.skipped}")
    print(f"Total debit:  {report.total_debit}")
    print(f"Total credit: {report.total_credit}")
    return 0 if report.total_debit == report.total_credit else 2


if __name__ == "__main__":
    sys.exit(main())
