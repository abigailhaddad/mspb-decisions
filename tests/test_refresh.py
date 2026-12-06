import json, os, sys
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import refresh


def df(*ids, date="2026-01-01"):
    return pd.DataFrame({"id": list(ids), "date": [date] * len(ids), "appellant": ["x"] * len(ids)})


def test_merge_first_run():
    merged, added, kept = refresh.merge(None, df("a", "b"))
    assert (len(merged), added, kept) == (2, 2, 0)


def test_merge_keeps_rows_that_left_the_manifests():
    merged, added, kept = refresh.merge(df("a", "b"), df("b", "c"))
    assert sorted(merged["id"]) == ["a", "b", "c"]
    assert (added, kept) == (1, 1)


def test_merge_new_row_replaces_old_by_id():
    old, new = df("a"), df("a")
    new["appellant"] = "changed"
    merged, added, _ = refresh.merge(old, new)
    assert list(merged["appellant"]) == ["changed"] and added == 0


class FakeResp:
    def __init__(self, status=200, payload=None, text_json=True):
        self.status_code, self._p, self._j = status, payload, text_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        if not self._j:
            raise ValueError("html")
        return self._p


def run_fetch(monkeypatch, tmp_path, resp):
    monkeypatch.setattr(refresh.requests, "get", lambda *a, **k: resp)
    refresh.fetch(str(tmp_path), pause=0)


def test_fetch_stops_on_429(monkeypatch, tmp_path):
    with pytest.raises(refresh.Blocked):
        run_fetch(monkeypatch, tmp_path, FakeResp(429))


def test_fetch_rejects_html(monkeypatch, tmp_path):
    with pytest.raises(ValueError):
        run_fetch(monkeypatch, tmp_path, FakeResp(200, text_json=False))


def test_fetch_rejects_small_manifest(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="only 3 rows"):
        run_fetch(monkeypatch, tmp_path, FakeResp(200, {"DOCUMENT_TYPE": "PRECEDENTIAL", "data": [1, 2, 3]}))


def test_published_read_error_is_not_first_run(monkeypatch):
    import urllib.error

    def boom(code):
        def f(url):
            raise urllib.error.HTTPError(url, code, "x", None, None)
        return f

    monkeypatch.setattr(refresh.pd, "read_parquet", boom(503))
    with pytest.raises(urllib.error.HTTPError):
        refresh.load_published()
    monkeypatch.setattr(refresh.pd, "read_parquet", boom(404))
    assert refresh.load_published() is None


def test_card_counts_come_from_the_table():
    import card
    d = pd.DataFrame({"type": ["precedential", "precedential", "nonprecedential"],
                      "date": ["1979-02-21", "2026-11-09", "2001-01-01"], "has_text": [False] * 3})
    c = card.render(d, [{"manifest": "m.json", "reason": "bad or blank date", "date": "1087/11/27"}], "2026-11-15")
    assert "3 decisions (2 precedential, 1 nonprecedential), 1979-02-21 to 2026-11-09" in c
    assert "`has_text` is false on every row" in c and "almost no" not in c
    assert "1 rows with no usable file name or date: `1087/11/27`" in c
    assert "Last refreshed 2026-11-15" in c


def dec(id, num="2026 MSPB 11", docket="DC-0752-20-0617-I-4", date="2026-11-19", type="precedential"):
    return pd.DataFrame({"id": [id], "date": [date], "decision_number": [num], "docket": [docket], "type": [type]})


def test_superseded_old_file_replaced_by_new_file_name():
    old = pd.concat([dec("a_4215591.pdf"), dec("a_4215620.pdf")], ignore_index=True)
    got = refresh.superseded(old, dec("a_4215620.pdf"))
    assert got == [{"id": "a_4215591.pdf", "replaced_by": "a_4215620.pdf"}]


def test_superseded_leaves_pairs_that_are_both_live():
    both = pd.concat([dec("x1.pdf"), dec("x2.pdf")], ignore_index=True)
    assert refresh.superseded(both, both) == []


def test_superseded_needs_same_docket_date_and_a_decision_number():
    old = pd.concat([dec("gone1.pdf", docket="OTHER-1"), dec("gone2.pdf", date="2026-01-01"),
                     dec("gone3.pdf", num=""), dec("gone4.pdf", type="nonprecedential")], ignore_index=True)
    assert refresh.superseded(old, dec("live.pdf", num="2026 MSPB 11")) == []
    assert refresh.superseded(None, dec("live.pdf")) == []


def test_typo_dates_are_kept_with_null_date_and_raw_date(tmp_path):
    import mspb
    rows = [{"FILE_NAME": "A_1.pdf", "ISSUED_DATE": "1087/11/27", "DOCKET_NBR": "DC-0752-20-0001-I-1"},
            {"FILE_NAME": "B_2.pdf", "ISSUED_DATE": "2026/11/03", "DOCKET_NBR": "DC-0752-20-0002-I-1"},
            {"FILE_NAME": "", "ISSUED_DATE": "2026/11/03"}]
    json.dump({"DOCUMENT_TYPE": "PRECEDENTIAL", "data": rows},
              open(tmp_path / "PrecedentialDecisions_Manifest.json", "w"))
    records, report = mspb.load_snapshot_report(str(tmp_path))
    bad = [r for r in records if r["file"] == "A_1.pdf"][0]
    assert bad["date"] is None and bad["raw_date"] == "1087/11/27"
    assert len(records) == 2 and len(report["undated"]) == 1 and len(report["excluded"]) == 1


def test_docket_parts_hyphenated_and_old_forms():
    import mspb
    assert mspb.docket_parts("DC-0752-20-0001-I-1") == ("DC", "0752")
    assert mspb.docket_parts("AT07528110259") == ("AT", "0752")      # 2026-12-06 health failure row
    assert mspb.docket_parts("AT831L8710387") == ("AT", "831L")      # 2026-12-06 health failure row
    assert mspb.docket_parts("CH075281F1758ADD") == ("CH", "0752")
    assert mspb.docket_parts("PH0752930146I1") == ("PH", "0752")
    assert mspb.docket_parts("NY075209139") == ("NY", "0752")
    assert mspb.docket_parts("HQ 12088110002") == ("HQ", "1208")
    # no code in the docket, or a code never seen hyphenated (a misread): no code
    assert mspb.docket_parts("DE920412I1") == ("", "")
    assert mspb.docket_parts("sf752980778_i2") == ("", "")
    assert mspb.docket_parts("") == ("", "")
