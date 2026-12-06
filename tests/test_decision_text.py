import os, shutil, subprocess, sys
from datetime import date
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import backfill_text, decision_text as dt, health, refresh

needs_pdftotext = pytest.mark.skipif(not os.path.exists(dt.PDFTOTEXT), reason="pdftotext not installed")


def make_pdf(path, text):
    """A one-page PDF with `text` (empty text makes a page with no text layer)."""
    body = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET" if text else ""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(body)} >>\nstream\n{body}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    x = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()
    open(path, "wb").write(out)


class Resp:
    def __init__(self, status=200, content=b""):
        self.status_code, self._c = status, content

    def iter_content(self, n):
        yield self._c

    def close(self):
        pass


def fake_get(responses):
    def get(url, **kw):
        assert kw["headers"]["User-Agent"] == "decision-text-mirror"
        r = responses[url]
        if isinstance(r, Exception):
            raise r
        return r
    return get


@needs_pdftotext
def test_extract_ok_and_no_text_layer(tmp_path):
    make_pdf(tmp_path / "a.pdf", "Hello Board")
    make_pdf(tmp_path / "b.pdf", "")
    assert dt.extract(str(tmp_path / "a.pdf")) == ("Hello Board", "ok")
    assert dt.extract(str(tmp_path / "b.pdf")) == ("", "no text layer")


def test_clean_pages():
    assert dt.clean(" one \n\x0c\n two\x0c") == "one\n\ntwo"


@needs_pdftotext
def test_fetch_text_statuses_and_pdf_deleted(tmp_path, monkeypatch):
    make_pdf(tmp_path / "ok.pdf", "Text here")
    make_pdf(tmp_path / "blank.pdf", "")
    r = {"u/ok": Resp(200, open(tmp_path / "ok.pdf", "rb").read()),
         "u/blank": Resp(200, open(tmp_path / "blank.pdf", "rb").read()),
         "u/404": Resp(404), "u/html": Resp(200, b"<html>"), "u/boom": ConnectionError("x"),
         "u/403": Resp(403)}
    monkeypatch.setattr(dt.requests, "get", fake_get(r))
    work = tmp_path / "work"
    work.mkdir()
    got = {k: dt.fetch_text(k, f"u/{k}", tmpdir=str(work)) for k in ["ok", "blank", "404", "html", "boom", "403"]}
    assert [got[k]["text_status"] for k in got] == ["ok", "no text layer", "fetch failed: HTTP 404",
                                                    "fetch failed: not a PDF", "fetch failed: ConnectionError",
                                                    "fetch failed: HTTP 403"]
    assert got["ok"]["text"] == "Text here" and got["ok"]["text_chars"] == 9
    assert got["404"]["text"] == "" and got["404"]["text_chars"] == 0
    assert got["ok"]["text_fetched"] == date.today().isoformat()
    assert os.listdir(work) == []  # no PDF or temp directory left behind


def test_fetch_many_stops_after_block_and_records_the_rest(monkeypatch):
    calls = []

    def get(url, **kw):
        calls.append(url)
        return Resp(429)
    monkeypatch.setattr(dt.requests.Session, "get", lambda self, url, **kw: get(url, **kw))
    sleeps = []
    recs = list(dt.fetch_many([("a", "u/a"), ("b", "u/b"), ("c", "u/c")], pause=1.0, sleep=sleeps.append))
    assert calls == ["u/a"] and sleeps == []
    assert [r["text_status"] for r in recs] == ["fetch failed: HTTP 429"] + ["fetch failed: blocked earlier in this run"] * 2


def test_fetch_many_pauses_between_requests(monkeypatch):
    monkeypatch.setattr(dt.requests.Session, "get", lambda self, url, **kw: Resp(404))
    sleeps = []
    list(dt.fetch_many([("a", "u/a"), ("b", "u/b"), ("c", "u/c")], pause=1.0, sleep=sleeps.append))
    assert sleeps == [1.0, 1.0]


def frame(*rows):
    return dt.to_frame([dt.record(i, t, s, "2026-12-01") for i, t, s in rows])


def test_merge_text_new_replaces_old_and_retry_ids():
    old = frame(("a", "", "fetch failed: HTTP 500"), ("b", "x", "ok"), ("c", "", "no text layer"))
    assert dt.retry_ids(old) == ["a"]
    merged = dt.merge_text(old, frame(("a", "now", "ok")))
    assert dict(zip(merged["id"], merged["text_status"])) == {"a": "ok", "b": "ok", "c": "no text layer"}
    assert dt.retry_ids(merged) == []


def decisions(*ids):
    return pd.DataFrame({"id": list(ids), "url": [f"u/{i}" for i in ids], "date": ["2026-12-01"] * len(ids)})


def test_backfill_todo_skips_finished_and_optionally_retries_failures():
    fin = frame(("a", "x", "ok"), ("b", "", "fetch failed: HTTP 500"))
    d = decisions("a", "b", "c")
    assert [i for i, _ in backfill_text.todo(d, fin)] == ["c"]
    assert sorted(i for i, _ in backfill_text.todo(d, fin, retry_failed=True)) == ["b", "c"]
    assert [i for i, _ in backfill_text.todo(d, None, ids=["b"])] == ["b"]


def test_backfill_resumes_from_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(dt.requests.Session, "get", lambda self, url, **kw: Resp(404))
    rows = [(i, f"u/{i}") for i in "abcde"]
    chunks = str(tmp_path / "chunks")
    # first run stops after three records (simulated by only passing three rows), chunk size 2
    backfill_text.run(rows[:3], chunks, chunk_size=2, sleep=lambda s: None)
    assert sorted(os.listdir(chunks)) == ["chunk-00000.parquet", "chunk-00001.parquet"]
    done = backfill_text.load_chunks(chunks)
    assert sorted(done["id"]) == ["a", "b", "c"]
    rest = backfill_text.todo(decisions(*"abcde"), done)
    assert sorted(i for i, _ in rest) == ["d", "e"]
    backfill_text.run(rest, chunks, chunk_size=2, sleep=lambda s: None)
    assert sorted(backfill_text.load_chunks(chunks)["id"]) == list("abcde")
    assert not [f for f in os.listdir(chunks) if f.startswith(".tmp")]


def test_refresh_text_todo_new_plus_failures_only():
    merged = decisions("a", "b", "c", "d")
    old = decisions("a", "b", "c")
    old_text = frame(("a", "x", "ok"), ("b", "", "fetch failed: HTTP 500"))
    # c is old with no text row: backlog for the backfill, not this run. d is new. b is a failure.
    assert sorted(i for i, _ in refresh.text_todo(merged, old, old_text)) == ["b", "d"]
    assert refresh.text_todo(merged, None, None) == []


# ---- health check ----
def dec(n, **over):
    d = pd.DataFrame({"id": [f"d{i}" for i in range(n)], "appellant": ["A"] * n, "agency": ["X"] * n,
                      "date": ["2026-12-01"] * n, "docket": ["DC-0752-26-0001-I-1"] * n,
                      "url": ["u"] * n, "case_kind": ["adverse action (ch. 75)"] * n,
                      "manifest": ["nonprecedential_NonPrecedentialDecisions_Manifest.json"] * n})
    for k, v in over.items():
        d[k] = v
    return d


TODAY = date(2026, 12, 4)


def test_health_passes():
    d = dec(20)
    t = frame(*[(i, "x", "ok") for i in d["id"]])
    rows, failures = health.run(d, t, list(d["id"]), TODAY)
    assert failures == [] and all(r[1] == "pass" for r in rows)
    assert "| check | result | detail |" in health.table(rows)


def test_health_nothing_added_passes_if_fresh():
    assert health.run(dec(3), frame(), [], TODAY)[1] == []


def test_health_fails_on_text_metadata_and_staleness():
    d = dec(20)
    d.loc[0:2, "appellant"] = ""            # 3 of 20 blank: over the 5% allowance (1)
    d.loc[0:5, "case_kind"] = "(unknown)"   # 6 of 20 > 20%
    ids = list(d["id"])
    t = frame(*[(i, "x", "ok") for i in ids[2:18]] + [(ids[0], "", "fetch failed: HTTP 404"), (ids[1], "", "no text layer")])
    # ids[18], ids[19] have no text row
    rows, failures = health.run(d, t, ids, date(2026, 12, 30))
    text = "\n".join(failures)
    assert "d0 (fetch failed: HTTP 404)" in text and "d1 (no text layer)" in text
    assert "d18 (no text row)" in text and "d19 (no text row)" in text
    assert "new decisions with text row" in text and "text ok" in text
    assert "appellant filled" in text and "case_kind" in text
    assert "newest decision within 21 days" in text and "2026-12-01 (29 days old)" in text


def test_health_skips_rows_added_from_archive_manifests():
    # 2026-12-06: keeping typo-dated rows added two 1980s archive rows with no date and no case code.
    d = dec(3, manifest="nonprecedential_NonPrecedentialDecisions_Manifest.json")
    d.loc[1:2, "manifest"] = "precedential_PrecedentialDecisions_Manifest_updMar2025.json"
    d.loc[1:2, "date"] = None
    d.loc[1:2, "case_kind"] = "(unknown)"
    t = frame(*[(i, "x", "ok") for i in d["id"]])
    rows, failures = health.run(d, t, list(d["id"]), TODAY)
    assert failures == []
    assert ("added rows from archive manifests (not checked)", "info", "2: d1, d2") in rows
    # the same rows from a live manifest still fail
    d["manifest"] = "precedential_PrecedentialDecisions_Manifest.json"
    assert len(health.run(d, t, list(d["id"]), TODAY)[1]) == 2


def test_health_main_exits_nonzero(tmp_path, monkeypatch):
    import json
    d = dec(2, date=date.today().isoformat())  # fresh, so only the missing text row fails
    d.to_parquet(tmp_path / "decisions.parquet")
    frame(("d0", "x", "ok")).to_parquet(tmp_path / "text.parquet")
    json.dump({"as_of": date.today().isoformat(), "added_ids": ["d0", "d1"]}, open(tmp_path / "summary.json", "w"))
    step = tmp_path / "step.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step))
    with pytest.raises(SystemExit, match="d1 \\(no text row\\)"):
        health.main(str(tmp_path))
    assert "FAIL" in step.read_text()


def test_merge_keep_done_never_loses_text():
    old = frame(("a", "x", "ok"), ("b", "", "fetch failed: HTTP 500"), ("c", "", "no text layer"))
    new = frame(("a", "", "fetch failed: HTTP 503"), ("b", "y", "ok"), ("c", "", "extract failed: x"), ("d", "", "fetch failed: x"))
    m = dt.merge_keep_done(old, new)
    assert dict(zip(m["id"], m["text_status"])) == {"a": "ok", "b": "ok", "c": "no text layer", "d": "fetch failed: x"}
    assert m.loc[m["id"] == "a", "text"].iloc[0] == "x"


def test_ci_publishes_on_a_clock_into_a_fresh_copy_and_stops_in_time(tmp_path, monkeypatch):
    import argparse
    published = {"t": frame(("a", "old", "ok"))}
    clock = [1000.0]
    monkeypatch.setattr(backfill_text.time, "time", lambda: clock[0])
    fetched = []

    def fetch(id_, url, session=None, tmpdir=None):
        clock[0] += 60  # each fetch "takes" a minute
        fetched.append(id_)
        if id_ == "c":  # the daily refresh adds a record while the backfill runs
            published["t"] = dt.merge_text(published["t"], frame(("z", "r", "ok")))
        return dt.record(id_, "t", "ok", "2026-12-01")

    monkeypatch.setattr(dt, "fetch_text", fetch)
    real = backfill_text.publish

    def pub(*a, **kw):
        published["t"] = real(*a, **kw)
        return published["t"]

    monkeypatch.setattr(backfill_text, "publish", pub)
    d = pd.DataFrame({"id": list("abcdef"), "url": [f"u/{i}" for i in "abcdef"],
                      "date": [f"2026-11-0{n}" for n in range(1, 7)]})
    args = argparse.Namespace(chunks=str(tmp_path / "c"), out=str(tmp_path / "text.parquet"), chunk_size=200, pause=0,
                              minutes=3.5, publish_every=2, upload_ci=False)
    rc = backfill_text.ci(args, read=lambda: published["t"].copy(), decisions=d, sleep=lambda s: None)
    assert rc == 0 and fetched == ["f", "e", "d", "c"]  # newest first; 4th starts at 3 min, before 3.5
    assert set(published["t"]["id"]) == {"a", "z", "f", "e", "d", "c"}
    assert published["t"].loc[published["t"]["id"] == "a", "text"].iloc[0] == "old"


def test_ci_stops_at_first_block(tmp_path, monkeypatch):
    import argparse
    calls = []
    monkeypatch.setattr(dt, "fetch_text", lambda i, u, s=None, t=None: calls.append(i) or dt.record(i, "", "fetch failed: HTTP 429", "2026-12-01"))
    d = decisions(*"abc")
    args = argparse.Namespace(chunks=str(tmp_path / "c"), out=str(tmp_path / "t.parquet"), chunk_size=200, pause=0,
                              minutes=60, publish_every=60, upload_ci=False)
    assert backfill_text.ci(args, read=lambda: None, decisions=d, sleep=lambda s: None) == 1
    assert len(calls) == 1 and len(backfill_text.load_chunks(args.chunks)) == 1
