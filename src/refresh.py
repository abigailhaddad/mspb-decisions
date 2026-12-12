"""Fetch MSPB's decision manifests, merge them into the Hugging Face dataset, upload.

    python src/refresh.py            # fetch, merge, upload (needs HF_TOKEN)
    python src/refresh.py --dry-run  # fetch and merge, write out/decisions.parquet, no upload

The dataset only grows. Rows already published are kept even if MSPB drops them from its
manifests, and a run that would shrink the dataset or that fetched a suspiciously small
manifest stops without uploading.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
from datetime import date

import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(__file__))
import decision_text as dt
import mspb
from agency_key import agency_key
import outcome
from hf_retry import hf_retry, require_token

BASE = "https://www.mspb.gov/decisions/"
UA = "abigailhaddad-research (github.com/abigailhaddad/mspb-decisions)"
REPO = "abigailhaddad/mspb-decisions"
FILE = "decisions.parquet"
TEXT_FILE = "text.parquet"
# Earlier text failures retried per run (new decisions are always fetched, however many).
MAX_RETRIES = 100
LISTING = [
    "precedential/PrecedentialDecisions_Manifest.json",
    "precedential/PrecedentialDecisions_Manifest_updMar2025.json",
    "precedential/PrecedentialDecisions_Manifest_Table.json",
    "nonprecedential/NonPrecedentialDecisions_Manifest.json",
    "nonprecedential/NonPrecedentialDecisions_Manifest-updmar2025.json",
    "nonprecedential/NonPrecedentialDecisions_Manifest_Table.json",
]
# A manifest much smaller than this was truncated or replaced. Sizes on 2026-11-08: 10,799 and 108.
MIN_ROWS = {"nonprecedential/NonPrecedentialDecisions_Manifest.json": 9000,
            "precedential/PrecedentialDecisions_Manifest_updMar2025.json": 15000}


class Blocked(Exception):
    pass


def fetch(outdir, pause=2.0):
    os.makedirs(outdir, exist_ok=True)
    for name in LISTING:
        time.sleep(pause)
        r = requests.get(BASE + name, headers={"User-Agent": UA}, timeout=120)
        if r.status_code in (403, 429):
            raise Blocked(f"{r.status_code} on {name}")
        r.raise_for_status()
        doc = r.json()  # raises if an HTML page came back
        if "data" not in doc or doc.get("DOCUMENT_TYPE") not in mspb.TYPE_OF_DOCUMENT:
            raise ValueError(f"{name}: not a decision manifest")
        if len(doc["data"]) < MIN_ROWS.get(name, 1):
            raise ValueError(f"{name}: only {len(doc['data'])} rows")
        with open(os.path.join(outdir, name.replace("/", "_")), "w", encoding="utf-8") as fh:
            json.dump(doc, fh)


def merge(old, new):
    """New rows win by id; rows only in old are kept. Returns (merged, added, kept_only_old)."""
    if old is None or old.empty:
        return new, len(new), 0
    newids = set(new["id"])
    kept = old[~old["id"].isin(newids)]
    added = len(newids - set(old["id"]))
    merged = pd.concat([new, kept], ignore_index=True).sort_values(["date", "id"], ascending=[False, True])
    return merged.reset_index(drop=True), added, len(kept)


def superseded(old, new):
    """Rows in old that MSPB re-posted under a new file name: the old row is not in the live manifests
    (`new`), and a live row has the same type, decision_number, docket and date (decision_number not blank).
    Returns [{"id", "replaced_by"}]. Pairs where both files are still live are not touched."""
    if old is None or old.empty:
        return []
    live = {}
    for r in new.itertuples():
        if r.decision_number:
            live.setdefault((r.type, r.decision_number, r.docket, r.date), r.id)
    out = []
    newids = set(new["id"])
    for r in old.itertuples():
        if r.id in newids or not r.decision_number:
            continue
        other = live.get((r.type, r.decision_number, r.docket, r.date))
        if other:
            out.append({"id": r.id, "replaced_by": other})
    return out


def load_published():
    """The published file, or None only when Hugging Face says it does not exist (404).
    Any other failure (429, 5xx, timeout) must stop the run: treating it as "first run" would
    publish only today's manifests and drop every row MSPB has since removed from them."""
    try:
        return hf_retry(pd.read_parquet, f"https://huggingface.co/datasets/{REPO}/resolve/main/{FILE}")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        print("no published file yet:", e)
        return None


def load_published_text():
    """The published text file, or None on a 404 (not uploaded yet). Other failures stop the run."""
    try:
        return hf_retry(pd.read_parquet, f"https://huggingface.co/datasets/{REPO}/resolve/main/{TEXT_FILE}")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        print("no published text file yet:", e)
        return None


def text_todo(merged, old, old_text):
    """[(id, url)] to fetch: decisions not in the published table (new this run), then earlier failures
    (up to MAX_RETRIES). Decisions that are old but have no text row yet are the backfill's job, not this run's."""
    new_ids = set(merged["id"]) - (set(old["id"]) if old is not None else set())
    if old is None:
        new_ids = set()  # first run ever: the backfill handles everything
    retry = set(dt.retry_ids(old_text)[:MAX_RETRIES]) & set(merged["id"])
    want = new_ids | retry
    d = merged[merged["id"].isin(want)].sort_values(["date", "id"], ascending=[False, True])
    return list(zip(d["id"], d["url"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--manifests", default="raw/manifests")
    args = ap.parse_args()
    if not args.dry_run:
        require_token()

    fetch(args.manifests)
    records, report = mspb.load_snapshot_report(args.manifests)
    new = pd.DataFrame(records)
    old = load_published()
    dropped = superseded(old, new)
    dropped_ids = {d["id"] for d in dropped}
    for d in dropped:
        print("dropping re-posted decision:", d["id"], "replaced by", d["replaced_by"])
    old_kept = old[~old["id"].isin(dropped_ids)] if old is not None else None
    merged, added, kept_old = merge(old_kept, new)
    if old is not None and len(merged) < len(old) - len(dropped_ids):
        sys.exit(f"would shrink the dataset: {len(old)} -> {len(merged)}; not uploading")
    if merged["id"].duplicated().any():
        sys.exit("duplicate ids; not uploading")
    old_text = load_published_text()
    fetched = dt.to_frame(dt.fetch_many(text_todo(merged, old, old_text), pause=1.0))
    text = dt.merge_text(old_text, fetched) if old_text is not None or len(fetched) else None
    if text is None:
        text = dt.to_frame([])
    text_dropped = int(text["id"].isin(dropped_ids).sum())
    text = text[~text["id"].isin(dropped_ids)]
    if text["id"].duplicated().any():
        sys.exit("duplicate text ids; not uploading")
    # has_text: True when text.parquet holds extracted text for the decision (text_status ok).
    # agency_key: recomputed for every row, so rows published before the column existed get it. Placed right after
    # `agency`, the order docs/tables.toml lists, which data_docs.py check requires.
    merged = merged.drop(columns="agency_key", errors="ignore")
    merged.insert(merged.columns.get_loc("agency") + 1, "agency_key", merged["agency"].map(agency_key))
    merged["has_text"] = merged["id"].isin(set(text.loc[text["text_status"] == "ok", "id"]))
    # petition_result / initial_decision_result: read from each decision's text by src/outcome.py (regular expressions
    # on the Board's capitalised operative sentence, no model). Recomputed every refresh, placed after has_text as
    # docs/tables.toml lists them. Null when there is no text.
    found = text.loc[text["text_status"] == "ok", ["id", "text"]].set_index("id")["text"].map(outcome.disposition)
    merged = merged.drop(columns=["petition_result", "initial_decision_result"], errors="ignore")
    at = merged.columns.get_loc("has_text") + 1
    merged.insert(at, "petition_result", merged["id"].map(found.map(lambda d: d["petition"] or "none found")))
    merged.insert(at + 1, "initial_decision_result", merged["id"].map(found.map(lambda d: ", ".join(d["initial_decision"]))))
    text_changed = len(fetched) > 0 or text_dropped > 0
    has_text_changed = old is not None and (
        old.set_index("id")["has_text"].reindex(merged["id"]).fillna(False).astype(bool).to_numpy()
        != merged["has_text"].to_numpy()).any()
    os.makedirs("out", exist_ok=True)
    dt.write_text(text, f"out/{TEXT_FILE}")
    merged.to_parquet(f"out/{FILE}", index=False)
    summary = {"as_of": date.today().isoformat(), "rows": len(merged), "added": added,
               "kept_only_in_old": kept_old, "excluded": report["excluded"],
               "superseded_dropped": dropped, "undated_kept": len(report["undated"]),
               "undated": report["undated"],
               "newest": str(merged["date"].dropna().max()), "text_fetched": len(fetched),
               "text_by_status": fetched["text_status"].value_counts().to_dict(),
               "added_ids": sorted(set(merged["id"]) - (set(old["id"]) if old is not None else set()))}
    json.dump(summary, open("out/summary.json", "w"), indent=1)
    print({k: v for k, v in summary.items() if k not in ("excluded", "added_ids", "undated")}, "excluded:", len(report["excluded"]))
    import card, data_docs
    # Data dictionary from out/decisions.parquet and docs/tables.toml; stops if the columns no longer match.
    dictionary = data_docs.markdown("out", level=2, source="the file in this dataset")
    with open("out/README.md", "w", encoding="utf-8") as fh:
        fh.write(card.render(merged, report["excluded"], summary["as_of"], dictionary))
    if args.dry_run or (added == 0 and not dropped and old is not None and not text_changed and not has_text_changed
                         and list(old.columns) == list(merged.columns)):   # a run that adds or moves a column uploads it
        print("nothing uploaded" if not args.dry_run else "dry run: nothing uploaded")
        return
    from huggingface_hub import CommitOperationAdd, HfApi
    hf_retry(
        HfApi().create_commit, repo_id=REPO, repo_type="dataset",
        operations=[CommitOperationAdd(path_in_repo=FILE, path_or_fileobj=f"out/{FILE}"),
                    CommitOperationAdd(path_in_repo=TEXT_FILE, path_or_fileobj=f"out/{TEXT_FILE}"),
                    CommitOperationAdd(path_in_repo="README.md", path_or_fileobj="out/README.md")],
        commit_message=f"Refresh {summary['as_of']}: +{added} decisions, {len(fetched)} text records, newest {summary['newest']}")


if __name__ == "__main__":
    try:
        main()
    except Blocked as e:
        sys.exit(f"MSPB blocked the fetch ({e}); stopping")
