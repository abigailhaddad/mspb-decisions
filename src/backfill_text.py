"""Backfill decision text for every decision in the table, resumable. Not part of the daily job.

    python src/backfill_text.py                       # all decisions without a finished text record
    python src/backfill_text.py --limit 30            # first 30 of them
    python src/backfill_text.py --ids-file ids.txt    # only these ids (one per line)
    python src/backfill_text.py --retry-failed        # also retry records whose status is a failure
    python src/backfill_text.py --combine             # write out/text.parquet from the chunks and stop
    python src/backfill_text.py --combine --upload    # ... and upload it (needs HF_TOKEN)

One request per second, User-Agent "decision-text-mirror". Records are written in chunks of 200 to
out/text_chunks/chunk-NNNNN.parquet as they come, and a re-run skips every id already in a chunk (or in the
text.parquet already published), so it picks up where it stopped. Each PDF is deleted right after extraction.
Stops on the first 403 or 429. The decisions table is read from out/decisions.parquet if it exists, else from
Hugging Face. Newest decisions are fetched first.
"""
import argparse
import glob
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import decision_text as dt
from hf_retry import hf_retry

REPO = "abigailhaddad/mspb-decisions"
TEXT_FILE = "text.parquet"
CHUNK_DIR = "out/text_chunks"


def load_chunks(chunk_dir):
    files = sorted(glob.glob(os.path.join(chunk_dir, "chunk-*.parquet")))
    if not files:
        return None
    df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    return df.drop_duplicates("id", keep="last").reset_index(drop=True)  # later chunks win


def next_chunk_number(chunk_dir):
    nums = [int(os.path.basename(f)[6:11]) for f in glob.glob(os.path.join(chunk_dir, "chunk-*.parquet"))]
    return max(nums, default=-1) + 1


def todo(decisions, finished, ids=None, retry_failed=False):
    """[(id, url)] for decisions with no record yet (newest first). `finished` is a text frame or None."""
    have = set()
    if finished is not None and not finished.empty:
        have = set(finished["id"] if not retry_failed else finished.loc[finished["text_status"].isin(dt.DONE), "id"])
    d = decisions[~decisions["id"].isin(have)]
    if ids is not None:
        d = d[d["id"].isin(set(ids))]
    d = d.sort_values(["date", "id"], ascending=[False, True])
    return list(zip(d["id"], d["url"]))


def write_chunk(records, chunk_dir):
    os.makedirs(chunk_dir, exist_ok=True)
    n = next_chunk_number(chunk_dir)
    tmp = os.path.join(chunk_dir, f".tmp-{n:05d}")
    dt.write_text(dt.to_frame(records), tmp)
    os.replace(tmp, os.path.join(chunk_dir, f"chunk-{n:05d}.parquet"))  # a chunk file is never half-written


def run(rows, chunk_dir, chunk_size=200, pause=1.0, sleep=None, tmpdir=None):
    """Fetch `rows`, writing a chunk every `chunk_size` records. Returns counts by status."""
    counts, buf = {}, []
    kw = {"sleep": sleep} if sleep else {}
    try:
        for rec in dt.fetch_many(rows, pause=pause, tmpdir=tmpdir, **kw):
            counts[rec["text_status"]] = counts.get(rec["text_status"], 0) + 1
            buf.append(rec)
            if len(buf) >= chunk_size:
                write_chunk(buf, chunk_dir)
                buf = []
                print(f"{sum(counts.values()):,} done", counts, flush=True)
    finally:
        if buf:
            write_chunk(buf, chunk_dir)  # also on Ctrl-C, so nothing fetched is lost
    return counts


def load_decisions(path):
    if os.path.exists(path):
        return pd.read_parquet(path)
    return hf_retry(pd.read_parquet, f"https://huggingface.co/datasets/{REPO}/resolve/main/decisions.parquet")


def load_published_text():
    import urllib.error
    try:
        return hf_retry(pd.read_parquet, f"https://huggingface.co/datasets/{REPO}/resolve/main/{TEXT_FILE}")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--decisions", default="out/decisions.parquet")
    ap.add_argument("--chunks", default=CHUNK_DIR)
    ap.add_argument("--out", default=f"out/{TEXT_FILE}")
    ap.add_argument("--chunk-size", type=int, default=200)
    ap.add_argument("--pause", type=float, default=1.0)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--ids-file")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--combine", action="store_true")
    ap.add_argument("--upload", action="store_true")
    args = ap.parse_args()

    published = load_published_text()
    chunks = load_chunks(args.chunks)
    if not args.combine:
        finished = dt.merge_text(published, chunks) if chunks is not None else published
        ids = [l.strip() for l in open(args.ids_file) if l.strip()] if args.ids_file else None
        rows = todo(load_decisions(args.decisions), finished, ids, args.retry_failed)
        if args.limit:
            rows = rows[:args.limit]
        print(f"{len(rows):,} decisions to fetch, about {len(rows) / 3600:.1f} hours at one request per second")
        counts = run(rows, args.chunks, args.chunk_size, args.pause)
        print("by status:", counts)
        chunks = load_chunks(args.chunks)
    if chunks is None:
        sys.exit("no chunks to combine")
    combined = dt.merge_text(published, chunks)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    dt.write_text(combined, args.out)
    print(f"wrote {args.out}: {len(combined):,} records,", combined["text_status"].value_counts().to_dict())
    if args.upload:
        from huggingface_hub import HfApi
        hf_retry(HfApi().upload_file, path_or_fileobj=args.out, path_in_repo=TEXT_FILE, repo_id=REPO,
                 repo_type="dataset", commit_message=f"Decision text backfill: {len(combined):,} records")


if __name__ == "__main__":
    main()
