#!/usr/bin/env python3
"""FDA inventories ETL.  python3 run_pipeline.py [fetch|build|check|all|status|letters-fetch|letters-extract] [--use-cache] [--only SET ...] [--no-details]"""
import argparse
import sys

from fdaetl import fetch as F


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", nargs="?", default="all", choices=["fetch", "build", "check", "all", "status", "letters-fetch", "letters-extract"])
    ap.add_argument("--use-cache", action="store_true", help="reuse files already in data/raw (no network)")
    ap.add_argument("--only", nargs="*", help="limit fetch to these sets")
    ap.add_argument("--no-details", action="store_true", help="skip GRAS detail pages")
    a = ap.parse_args()
    if a.stage == "status":
        F.check_updates()
        return
    if a.stage == "letters-fetch":
        from fdaetl import letters_fetch
        letters_fetch.main([])
        return
    if a.stage == "letters-extract":
        from fdaetl import letters_extract
        letters_extract.main()
        return
    if a.stage in ("fetch", "all"):
        F.fetch_all(use_cache=a.use_cache, only=a.only, details=not a.no_details)
    if a.stage in ("build", "all"):
        from fdaetl import build
        build.build()
        from fdaetl import letters_extract  # build replaces fda.db, so re-attach the letters table from the cache
        letters_extract.main()
    if a.stage in ("check", "all"):
        from fdaetl import checks
        checks.run()


if __name__ == "__main__":
    sys.exit(main())
