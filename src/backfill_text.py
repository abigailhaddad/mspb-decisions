"""Backfill decision text for every decision in the table, resumable. Not part of the daily job.

    python src/backfill_text.py                       # all decisions without a finished text record
    python src/backfill_text.py --limit 30            # first 30 of them
    python src/backfill_text.py --ids-file ids.txt    # only these ids (one per line)
    python src/backfill_text.py --retry-failed        # also retry records whose status is a failure
    python src/backfill_text.py --combine             # write out/text.parquet from the chunks and stop
    python src/backfill_text.py --combine --upload    # ... and upload it (needs HF_TOKEN)
    python src/backfill_text.py --minutes 320 --publish-every 60   # what the backfill workflow runs

With --minutes (.github/workflows/text-backfill.yml): fetch decisions without a finished record (failures
retried), newest first, and every --publish-every minutes merge this run's chunks into a fresh download of the
published text.parquet and upload it (needs HF_TOKEN; without it, only writes --out). No new fetch starts after
--minutes; then it publishes once more and exits, so a GitHub job killed at its 6-hour limit loses at most one
interval. A failed try never replaces a finished record, and a publish that would shrink the table stops.
Stops at the first 403 or 429 and exits 1.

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
import time

import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import decision_text as dt
from hf_retry import hf_retry, require_token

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


def run(rows, chunk_dir, chunk_size=200, pause=1.0, sleep=None, tmpdir=None, stop_at=None, every=None,
        on_tick=None, stop_on_block=False):
    """Fetch `rows`, writing a chunk every `chunk_size` records. Returns counts by status.
    stop_at: a time.time() after which no new fetch starts. every/on_tick: call on_tick() (after writing the
    buffer) every `every` seconds. stop_on_block: stop at the first 403/429 instead of recording the rest."""
    counts, buf = {}, []
    kw = {"sleep": sleep} if sleep else {}
    tick = time.time()
    gen = dt.fetch_many(rows, pause=pause, tmpdir=tmpdir, **kw)
    try:
        while True:
            if stop_at and time.time() >= stop_at:
                print(f"time is up after {sum(counts.values()):,}", flush=True)
                break
            rec = next(gen, None)
            if rec is None:
                break
            counts[rec["text_status"]] = counts.get(rec["text_status"], 0) + 1
            buf.append(rec)
            if len(buf) >= chunk_size:
                write_chunk(buf, chunk_dir)
                buf = []
                print(f"{sum(counts.values()):,} done", counts, flush=True)
            if stop_on_block and dt.blocked(rec):
                print("STOP: MSPB answered", rec["text_status"], flush=True)
                break
            if on_tick and every and time.time() - tick >= every:
                if buf:
                    write_chunk(buf, chunk_dir)
                    buf = []
                on_tick()
                tick = time.time()
    finally:
        gen.close()
        if buf:
            write_chunk(buf, chunk_dir)  # also on Ctrl-C, so nothing fetched is lost
    return counts


def publish(chunk_dir, out, read=None, upload=True):
    """Merge the chunks into a fresh copy of the published text.parquet, write `out`, upload it.
    Reading it fresh keeps records the daily refresh added since this run started."""
    chunks = load_chunks(chunk_dir)
    if chunks is None:
        print("publish: no chunks, nothing to do", flush=True)
        return None
    published = (read or load_published_text)()
    combined = dt.merge_keep_done(published, chunks)
    n_old = 0 if published is None else len(published)
    if len(combined) < n_old or not combined["id"].is_unique:
        sys.exit(f"STOP: merged table has {len(combined):,} records (published {n_old:,}) or repeated ids; nothing uploaded")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    dt.write_text(combined, out)
    print(f"publish: {len(combined):,} records ({len(combined) - n_old:+,}), {len(chunks):,} from this backfill;",
          combined["text_status"].value_counts().to_dict(), flush=True)
    if upload and os.environ.get("HF_TOKEN"):
        from huggingface_hub import HfApi
        hf_retry(HfApi().upload_file, path_or_fileobj=out, path_in_repo=TEXT_FILE, repo_id=REPO, repo_type="dataset",
                 commit_message=f"Decision text backfill: {len(combined):,} records ({len(combined) - n_old:+,})")
    elif upload:
        print("publish: HF_TOKEN is not set, so nothing was uploaded", flush=True)
    return combined


def ci(args, read=None, decisions=None, sleep=None):
    if args.upload_ci:
        require_token()   # before hours of fetching, not after: an empty secret must not end the run green
    start = time.time()
    read = read or load_published_text
    published = read()
    chunks = load_chunks(args.chunks)
    finished = dt.merge_keep_done(published, chunks) if chunks is not None else published
    dec = decisions if decisions is not None else load_decisions(args.decisions)
    rows = todo(dec, finished, retry_failed=True)
    print(f"{len(dec):,} decisions, {0 if finished is None else len(finished):,} text records, {len(rows):,} to fetch "
          f"(about {len(rows) / 3600:.1f} hours); fetching for at most {args.minutes:.0f} minutes, publishing every "
          f"{args.publish_every:.0f}", flush=True)
    if not rows:
        return 0
    pub = lambda: publish(args.chunks, args.out, read=read, upload=args.upload_ci)
    counts = run(rows, args.chunks, args.chunk_size, args.pause, sleep=sleep, stop_at=start + args.minutes * 60,
                 every=args.publish_every * 60, on_tick=pub, stop_on_block=True)
    pub()
    print(f"fetched {sum(counts.values()):,}; {len(rows) - sum(counts.values()):,} left for the next run;", counts, flush=True)
    return 1 if any(dt.blocked({"text_status": k}) for k in counts) else 0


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
    ap.add_argument("--minutes", type=float, help="batch mode for the workflow; see the docstring")
    ap.add_argument("--publish-every", type=float, default=60)
    args = ap.parse_args()
    if args.minutes:
        args.upload_ci = True
        sys.exit(ci(args))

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
