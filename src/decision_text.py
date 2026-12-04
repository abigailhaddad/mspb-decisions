"""Decision text: download one decision PDF from mspb.gov, extract its text, delete the PDF.

One record per decision, keyed by the decisions table's `id`:

    id, text, text_chars, text_status, text_fetched

`text_status` is always set, so a failure is a row, never a silent skip:
    ok                           text extracted
    no text layer                the PDF opened but has no text (a scan). No OCR is attempted; text is empty.
    fetch failed: HTTP 404       mspb.gov answered with that status (also 403, 429, 500, ...)
    fetch failed: ConnectionError   no answer (the exception name)
    fetch failed: not a PDF      HTTP 200 but the body is not a PDF (an HTML error page)
    fetch failed: blocked earlier in this run   not tried because mspb.gov already sent 403 or 429
    extract failed: ...          pdftotext could not read the file

Text comes from `pdftotext` in reading order, not `-layout` (which interleaves columns and drops
footnote numbers into sentences). The PDF goes into a temp directory and is deleted straight away.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date

import pandas as pd
import requests

UA = "decision-text-mirror"
PDFTOTEXT = shutil.which("pdftotext") or "/opt/homebrew/bin/pdftotext"
COLUMNS = ["id", "text", "text_chars", "text_status", "text_fetched"]
DONE = ("ok", "no text layer")  # anything else is retried
MAX_PDF_BYTES = 100 * 1024 * 1024


class Blocked(Exception):
    pass


def record(id_, text, status, fetched=None):
    return {"id": id_, "text": text, "text_chars": len(text), "text_status": status,
            "text_fetched": fetched or date.today().isoformat()}


def clean(raw):
    """pdftotext puts a form feed after each page; make that a blank line and trim the ends."""
    return "\n\n".join(p.strip() for p in raw.split("\f") if p.strip())


def extract(pdf_path):
    """(text, status) for a PDF on disk. Reading order (no -layout), UTF-8."""
    try:
        p = subprocess.run([PDFTOTEXT, "-enc", "UTF-8", pdf_path, "-"], capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        return "", "extract failed: pdftotext timed out"
    if p.returncode != 0:
        return "", f"extract failed: pdftotext exit {p.returncode}: {p.stderr.decode('utf-8', 'replace').strip()[:100]}"
    text = clean(p.stdout.decode("utf-8", "replace"))
    return (text, "ok") if text else ("", "no text layer")


def fetch_text(id_, url, session=None, tmpdir=None, timeout=60):
    """Download, extract, delete. Returns a record. Raises Blocked (after the record is lost to the caller:
    use `fetch_many`, which records it) only on 403/429."""
    get = (session or requests).get
    d = tempfile.mkdtemp(prefix="mspb-pdf-", dir=tmpdir)
    path = os.path.join(d, "decision.pdf")
    try:
        try:
            r = get(url, headers={"User-Agent": UA}, timeout=timeout, stream=True)
        except Exception as e:
            return record(id_, "", f"fetch failed: {type(e).__name__}")
        try:
            if r.status_code != 200:
                return record(id_, "", f"fetch failed: HTTP {r.status_code}")
            size = 0
            with open(path, "wb") as fh:
                for part in r.iter_content(65536):
                    size += len(part)
                    if size > MAX_PDF_BYTES:
                        return record(id_, "", "fetch failed: file over 100 MB")
                    fh.write(part)
        except Exception as e:
            return record(id_, "", f"fetch failed: {type(e).__name__}")
        finally:
            r.close()
        with open(path, "rb") as fh:
            if fh.read(5) != b"%PDF-":
                return record(id_, "", "fetch failed: not a PDF")
        text, status = extract(path)
        return record(id_, text, status)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def blocked(rec):
    return rec["text_status"] in ("fetch failed: HTTP 403", "fetch failed: HTTP 429")


def fetch_many(rows, pause=1.0, tmpdir=None, sleep=time.sleep):
    """Yield one record per (id, url) in `rows`, `pause` seconds apart. After a 403 or 429 the record for
    that decision is yielded, then every remaining decision gets a 'blocked earlier' record without a request."""
    session = requests.Session()
    stop = False
    first = True
    for id_, url in rows:
        if stop:
            yield record(id_, "", "fetch failed: blocked earlier in this run")
            continue
        if not first:
            sleep(pause)
        first = False
        rec = fetch_text(id_, url, session, tmpdir)
        stop = blocked(rec)
        yield rec


def to_frame(records):
    df = pd.DataFrame(records, columns=COLUMNS)
    return df.astype({"text_chars": "int64"})


def merge_text(old, new):
    """New records replace old ones by id. `old` may be None."""
    if old is None or old.empty:
        return new.reset_index(drop=True)
    kept = old[~old["id"].isin(set(new["id"]))]
    return pd.concat([kept, new], ignore_index=True).sort_values("id").reset_index(drop=True)


def merge_keep_done(old, new):
    """merge_text(), except a failed try never replaces a record that is already done (ok or no text layer)."""
    if old is None or old.empty:
        return merge_text(old, new)
    done = set(old.loc[old["text_status"].isin(DONE), "id"])
    drop = new["id"].isin(done) & ~new["text_status"].isin(DONE)
    return merge_text(old, new[~drop])


def write_text(df, path):
    df.to_parquet(path, index=False, compression="zstd")


def retry_ids(text):
    """Ids whose last attempt failed (not ok, not no text layer)."""
    if text is None or text.empty:
        return []
    return text.loc[~text["text_status"].isin(DONE), "id"].tolist()
