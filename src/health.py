"""End-of-run health check. Exits non-zero (failing the workflow) when the data is incomplete.

    python src/health.py            # reads out/decisions.parquet, out/text.parquet, out/summary.json

Checks, on the decisions added in this run (`added_ids` in out/summary.json) and on the newest decision:
  1. every added decision has a text row, and at least TEXT_OK_SHARE of them have text_status "ok";
  2. appellant, agency, date, docket and url are filled on added rows (at most BLANK_SHARE blank per field, but
     one row is always allowed), and case_kind is not "(unknown)" on more than UNKNOWN_KIND_SHARE of them;
  3. the newest decision is no more than STALE_DAYS old (the source stopped publishing, or the manifests went stale).
Rows added from the older archive manifests (anything but the two live listing manifests in LIVE_MANIFESTS) are not
new decisions: they appear when a code change keeps rows it used to drop (2026-12-06: two 1980s rows with typo dates).
They are listed in an "info" row and left out of checks 1 and 2, which are about the fetch of new decisions.
Prints a table and appends it to $GITHUB_STEP_SUMMARY when that is set. A run that added nothing passes checks 1
and 2 trivially; check 3 and "text rows exist for earlier text failures" still apply.
"""
import json
import math
import os
import sys
from datetime import date

import pandas as pd

# 95%: a decision whose PDF has no text layer (a scan) or that MSPB 404s is a real, occasional outcome, but a
# run where more than 1 in 20 new decisions has no text means the fetch is broken or MSPB changed something.
TEXT_OK_SHARE = 0.95
# Fields that must be filled on a new row. One blank row is tolerated (an appellant can be missing); more is not.
REQUIRED = ["appellant", "agency", "date", "docket", "url"]
BLANK_SHARE = 0.05
# In 2026 rows 0.1% have no case code ("(unknown)"); older precedential rows are mostly unknown, but those are not new.
UNKNOWN_KIND_SHARE = 0.20
# The manifests MSPB keeps adding new decisions to (mspb.PRIORITY[:2]); the `manifest` column carries a type prefix.
LIVE_MANIFESTS = ("PrecedentialDecisions_Manifest.json", "NonPrecedentialDecisions_Manifest.json")
# MSPB issued decisions on a new day at least every 16 days since mid-2025 (longest gap).
STALE_DAYS = 21


def _blank(s):
    return s.isna() | s.astype(str).str.strip().isin(["", "(blank)"])


def run(decisions, text, added_ids, today=None):
    """Returns (rows, failures): rows are (check, result, detail) for the summary table."""
    today = today or date.today()
    rows, failures = [], []

    def add(name, ok, detail):
        rows.append((name, "pass" if ok else "FAIL", detail))
        if not ok:
            failures.append(f"{name}: {detail}")

    added = decisions[decisions["id"].isin(set(added_ids))]
    live = added["manifest"].astype(str).str.endswith(LIVE_MANIFESTS)
    new, archive = added[live], added[~live]
    if len(archive):
        rows.append(("added rows from archive manifests (not checked)", "info",
                     f"{len(archive)}: {', '.join(archive['id'][:10])}"))
    n = len(new)
    t = text[text["id"].isin(set(new["id"]))] if n else text.iloc[0:0]
    missing = sorted(set(new["id"]) - set(t["id"]))
    ok_n = int((t["text_status"] == "ok").sum())
    bad = t[t["text_status"] != "ok"]
    listing = "; ".join(f"{i} ({s})" for i, s in zip(bad["id"], bad["text_status"]))
    listing += ("; " if listing and missing else "") + "; ".join(f"{i} (no text row)" for i in missing)
    share = ok_n / n if n else 1.0
    add("new decisions with text row", not missing, f"{n - len(missing)} of {n}")
    add(f"new decisions with text ok (>= {TEXT_OK_SHARE:.0%})", share >= TEXT_OK_SHARE,
        f"{ok_n} of {n}" + (f"; not ok: {listing}" if listing else ""))

    allowed = max(1, math.floor(BLANK_SHARE * n))
    for col in REQUIRED:
        b = new[_blank(new[col])]
        add(f"new rows with {col} filled", len(b) <= allowed,
            f"{n - len(b)} of {n}" + (f"; blank: {', '.join(b['id'][:10])}" if len(b) else ""))
    unk = new[new["case_kind"] == "(unknown)"]
    add(f"new rows with known case_kind (<= {UNKNOWN_KIND_SHARE:.0%} unknown)",
        len(unk) <= max(1, math.floor(UNKNOWN_KIND_SHARE * n)),
        f"{n - len(unk)} of {n}" + (f"; unknown: {', '.join(unk['id'][:10])}" if len(unk) else ""))

    newest = pd.to_datetime(decisions["date"]).max().date()
    age = (today - newest).days
    add(f"newest decision within {STALE_DAYS} days", age <= STALE_DAYS, f"{newest} ({age} days old)")
    return rows, failures


def table(rows):
    out = ["| check | result | detail |", "|---|---|---|"]
    out += [f"| {a} | {b} | {c.replace('|', '/')} |" for a, b, c in rows]
    return "\n".join(out)


def main(out="out"):
    summary = json.load(open(os.path.join(out, "summary.json")))
    if summary["as_of"] != date.today().isoformat():
        sys.exit(f"HEALTH CHECK: out/summary.json is from {summary['as_of']}, not today; the refresh did not write it")
    rows, failures = run(pd.read_parquet(os.path.join(out, "decisions.parquet")),
                         pd.read_parquet(os.path.join(out, "text.parquet")), summary["added_ids"])
    md = "### Health check\n\n" + table(rows) + "\n"
    print(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(md)
    if failures:
        sys.exit("HEALTH CHECK FAILED:\n  " + "\n  ".join(failures))


if __name__ == "__main__":
    main()
