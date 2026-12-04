# mspb-decisions

A copy of the decision listing the Merit Systems Protection Board publishes, as one table on Hugging Face: https://huggingface.co/datasets/abigailhaddad/mspb-decisions. Not affiliated with MSPB.

It reads the JSON manifests behind https://www.mspb.gov/decisions/ (dates, docket, appellant, agency, order title, PDF link). The manifests have no outcome and no posted date, so the table can't say who won. Browse it at the explorer site (see HANDOFF.md).

A GitHub Action runs every day, adds new decisions, fetches the text of each new decision's PDF, and uploads only if something changed. The dataset never shrinks: a decision MSPB drops from its manifests stays.

## Run it

    pip install -r requirements-dev.txt
    python -m pytest tests
    python src/refresh.py --dry-run     # fetch and merge, write out/decisions.parquet, upload nothing
    HF_TOKEN=... python src/refresh.py  # the real thing

`src/mspb.py` turns the manifests into rows. Several MSPB manifests stopped updating in September 2026, so the current listing manifests are read first and the stale ones are unioned in by file name.

## Data dictionary

[`docs/data_dictionary.md`](docs/data_dictionary.md) lists every column of the table with its type, a description, the share of rows that have a value, and an example. Types, counts and examples are read from the published parquet files; descriptions are in [`docs/tables.toml`](docs/tables.toml), written from the code that builds each column. Regenerate it with

    python src/data_docs.py fetch data   # download the current files from Hugging Face
    python src/data_docs.py write data   # write docs/data_dictionary.md

`src/refresh.py` puts the same section on the Hugging Face dataset card. Both stop with an error if a parquet column has no description in `docs/tables.toml` or a described column is gone, and the daily workflow runs that check too.

## Decision text

`text.parquet` (config `text`) has one row per decision whose PDF was fetched: `id` (same as `decisions.id`), `text`, `text_chars`, `text_status`, `text_fetched`. `decisions.has_text` is true when the decision's `text_status` is `ok`. Text comes from `pdftotext` in reading order (no `-layout`), no OCR: a PDF with no text layer gets empty text and status `no text layer`. A failed download is a row too (`fetch failed: HTTP 404`, ...) and is retried by the daily job (up to 100 per run). Page numbers and footnotes stay in the text: footnote markers appear inline as a lone digit and footnote text at the bottom of its page. Bold or italic runs sometimes split a sentence with a blank line. PDFs from the 1970s to 1990s carry an older scan's embedded OCR, errors included.

The daily job fetches text for decisions new that day (one request per second, User-Agent `decision-text-mirror`) and then runs `src/health.py`, which fails the run if new decisions lack text or metadata or the newest decision is stale. Older decisions are filled by the resumable backfill. `.github/workflows/text-backfill.yml` runs it every 6 hours in batches (`--minutes 320 --publish-every 60`: up to 5 h 20 min of fetching, uploading every hour into a fresh download of `text.parquet`, so the daily job's records are kept; a failed try never replaces a finished record). Once nothing is left, a run takes about a minute. By hand:

    python src/backfill_text.py --limit 30           # try a few
    python src/backfill_text.py                      # everything not yet fetched; safe to stop and re-run
    python src/backfill_text.py --combine --upload   # merge chunks into out/text.parquet and upload (needs HF_TOKEN)

`pdftotext` (poppler) must be installed. The SQLite download leaves `text` out; it would make the file several times larger.

## SQLite download

The daily workflow builds `mspb-decisions.sqlite` from the files on Hugging Face (table `decisions`, plus `_source`, which records the Hugging Face commit) and attaches it to the GitHub release [`latest-data`](https://github.com/abigailhaddad/mspb-decisions/releases/tag/latest-data). The release is replaced whenever the Hugging Face commit changes. To build it yourself:

    python src/build_sqlite.py data mspb-decisions.sqlite
