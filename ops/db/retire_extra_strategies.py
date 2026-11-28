#!/usr/bin/env python3
"""Owner-run data step: clear the retired per-account strategy opt-in (`trading_accounts.extra_strategies`). docs/safety/bot_wide_features.md.

    python3 ops/db/retire_extra_strategies.py --db /path/to/mba_bot.db                     # report only (the default): changes nothing
    python3 ops/db/retire_extra_strategies.py --db /path/to/mba_bot.db --apply --backup old_values.csv

The bot no longer reads the column: which strategies trade is the bot-level setting ENABLED_STRATEGIES, the same for every account. Clearing the column therefore changes NO behaviour; it only removes a value that
looks like a grant but is not one. Report mode opens the database read-only and prints how many accounts hold each value (no account id, no e-mail). --apply first writes the old values (account id, value) to the
backup file you name, then sets every non-empty value to NULL in ONE transaction. Run it after a backup of the database. Claude does not run it. Needs no key and imports nothing from the bot."""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from collections import Counter


def report(con: sqlite3.Connection) -> list[str]:
    rows = con.execute("SELECT extra_strategies FROM trading_accounts").fetchall()
    held = Counter((r[0] or "").strip() for r in rows if (r[0] or "").strip())
    out = [f"accounts: {len(rows)}; with a non-empty extra_strategies value: {sum(held.values())}"]
    for value, n in sorted(held.items()):
        out.append(f"  {n} account(s) hold {value!r}")
    out.append("The bot does not read this column: clearing it changes no behaviour.")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Clear the retired extra_strategies column (report only unless --apply).")
    ap.add_argument("--db", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup", default=None, help="file that receives the old (account id, value) pairs before anything is changed; required with --apply")
    a = ap.parse_args(argv)
    if a.apply and not a.backup:
        print("--apply needs --backup FILE (the old values are written there first).", file=sys.stderr)
        return 2
    con = sqlite3.connect(f"file:{a.db}?mode={'rw' if a.apply else 'ro'}", uri=True)
    try:
        if not a.apply:
            con.execute("PRAGMA query_only = ON")
        print("\n".join(report(con)))
        if not a.apply:
            return 0
        rows = con.execute("SELECT id, extra_strategies FROM trading_accounts WHERE extra_strategies IS NOT NULL AND TRIM(extra_strategies) <> ''").fetchall()
        with open(a.backup, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["account_id", "extra_strategies"])
            w.writerows(rows)
        with con:
            con.execute("UPDATE trading_accounts SET extra_strategies = NULL WHERE extra_strategies IS NOT NULL")
        print(f"backup of {len(rows)} value(s) written to {a.backup}; the column is now empty everywhere.")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
