#!/usr/bin/env python3
"""FDA inventories ETL.  python3 run_pipeline.py [fetch|build|check|all|status|refresh|letters-fetch|letters-extract|webhooks] [--use-cache] [--only SET ...] [--no-details] [--force]"""
import argparse
import sys

from fdaetl import fetch as F


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", nargs="?", default="all", choices=["fetch", "build", "check", "all", "status", "refresh", "letters-fetch", "letters-extract", "webhooks", "state-laws", "alerts", "ndi"])
    ap.add_argument("--use-cache", action="store_true", help="reuse files already in data/raw (no network)")
    ap.add_argument("--only", nargs="*", help="limit fetch to these sets")
    ap.add_argument("--no-details", action="store_true", help="skip GRAS detail pages")
    ap.add_argument("--force", action="store_true", help="for refresh: run full pipeline even if status reports no changed inventories")
    ap.add_argument("--cadence", choices=["daily", "weekly"], default="daily", help="for alerts: digest cadence")
    ap.add_argument("--dry-run", action="store_true", help="for alerts: render and log digests without sending email")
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
    if a.stage == "webhooks":
        import json
        from fdaapi import webhooks
        res = webhooks.dispatch_pending()
        print("webhooks:", json.dumps(res))
        return 0
    if a.stage == "state-laws":
        import json
        from fdaetl import state_laws
        res = state_laws.load_into_db()
        print("state-laws:", json.dumps(res))
        return 0
    if a.stage == "ndi":
        import json
        from fdaetl import ndi
        if not a.use_cache:
            ndi.fetch_sources()
        res = ndi.load_into_db()
        print("ndi:", json.dumps(res))
        return 0
    if a.stage == "alerts":
        import json
        from fdaapi import alerts
        res = alerts.run_digests(cadence=a.cadence, dry_run=a.dry_run)
        print("alerts:", json.dumps(res))
        return 0
    if a.stage == "refresh":
        changed = F.check_updates()
        if not changed and not a.force:
            print("refresh: no inventories changed; skipping full fetch/build (pass --force to run anyway)")
            return 0
        F.fetch_all(use_cache=a.use_cache, only=a.only, details=not a.no_details)
        from fdaetl import build, letters_fetch, letters_extract, checks, ledger
        run_id = build.build()
        letters_fetch.main([])
        letters_extract.main(run_id=run_id)
        ledger.save_snapshot(run_id=run_id)
        checks.run()
        try:
            import json
            from fdaapi import webhooks
            res = webhooks.dispatch_pending()
            print("webhooks:", json.dumps(res))
        except Exception as e:
            print("webhooks dispatch warning:", repr(e))
        return 0
    if a.stage in ("fetch", "all"):
        F.fetch_all(use_cache=a.use_cache, only=a.only, details=not a.no_details)
    run_id = None
    if a.stage in ("build", "all"):
        from fdaetl import build, letters_extract
        run_id = build.build()
        letters_extract.main(run_id=run_id)
    if a.stage in ("check", "all"):
        from fdaetl import checks
        checks.run()


if __name__ == "__main__":
    sys.exit(main())
