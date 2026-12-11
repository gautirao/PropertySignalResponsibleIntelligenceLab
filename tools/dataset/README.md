# tools/dataset/

The dedicated, minimal export/preparation tooling for issue #2. This is
the **only** place in this repository permitted to hold a production
database connection or production credentials — see
`governance/research-principles.md` (principle 1) and the top-level
`README.md`'s production-connection boundary.

## The two scripts, and why they're separate

```text
export_snapshot.py   → the ONLY script with production DB access.
                        Read-only connection, fails loudly if SUPABASE_*
                        env vars are missing, writes data/raw/<snapshot>/
                        and nothing else. No cleaning, no modelling.

prepare_dataset.py   → NO production DB access, ever. Reads a data/raw/
                        snapshot already on disk and writes a cleaned,
                        minimised, research-ready data/processed/<snapshot>/.
```

Keeping them separate means a bug or change in the cleaning/preparation
logic can never accidentally gain a production connection, and every
experiment downstream can point at a `git diff` of `prepare_dataset.py`
to see exactly what transformation produced the dataset it's using.

## Set up the environment

The interpreter version is pinned at the repository root (`.python-version`);
this directory's own dependencies are pinned in `requirements.txt`:

```bash
# from the repository root
pip install -r tools/dataset/requirements.txt
```

## Run

```bash
# 1. dedicated export — requires repository-root .env with
#    SUPABASE_DB_HOST, SUPABASE_DB_PORT, SUPABASE_DB_NAME,
#    SUPABASE_DB_USER, SUPABASE_DB_PASSWORD (never committed)
python3 tools/dataset/export_snapshot.py

# 2. preparation — no credentials needed, reads the raw snapshot from disk
python3 tools/dataset/prepare_dataset.py

# 3. offline guardrail and transformation tests — no credentials or DB access
python3 -m unittest discover -s tests -v
```

### Expected outputs

- When payloads already exist locally (`verify` mode):
  - `export_snapshot.py`: `Snapshot 'ps-dataset-20260930-v001' already taken; existing payload checksum matches the committed manifest. Nothing to do.`
  - `prepare_dataset.py`: `Processed dataset 'ps-dataset-20260930-v001-processed' already built; existing payload checksum matches the committed manifest. Nothing to do.`
- On a fresh clone (`reproduce` mode, payloads absent):
  - `export_snapshot.py`: `Reproduced payload for snapshot 'ps-dataset-20260930-v001' matches the committed manifest checksum; installed at data/raw/ps-dataset-20260930-v001/payload/property_listings_bangalore_residential_sale.csv.` and `No credential values were printed.`
  - `prepare_dataset.py`: `Reproduced payload for 'ps-dataset-20260930-v001-processed' matches the committed manifest checksum; installed at data/processed/ps-dataset-20260930-v001-processed/payload/bangalore_residential_sale_processed.csv.`
- Offline tests: `Ran 17 tests ... OK`.

## Snapshots are immutable — but still reproducible from a fresh clone

A taken snapshot is a fixed, versioned artefact — see
`data/raw/README.md` and `research/experiment-conventions.md` ("never
reuse a dataset version for a different snapshot"). Both scripts decide
what to do based on what already exists for the current snapshot id (see
`snapshot_action` in `_common.py`):

| Manifest exists? | Payload exists? | `--allow-overwrite`? | Action |
|---|---|---|---|
| no | — | — | **create**: fresh extraction, writes payload + manifest. |
| yes | yes | no | **verify**: checks the existing payload's sha256 against the committed manifest. Matches → prints and exits cleanly, nothing written. Mismatch → hard error (payload may be corrupted/stale); neither file is touched. |
| yes | no | no | **reproduce**: this is the normal case right after a fresh `git clone`, since payloads are gitignored. Re-derives the payload to a temp file, compares its sha256 against the committed manifest, and only installs it if it matches exactly. The manifest is never rewritten in this path. A checksum mismatch here means the underlying data has genuinely changed since the snapshot was taken (e.g. production data changed for `export_snapshot.py`) — that's a hard failure telling you to take a new snapshot id, not something this script will paper over. |
| yes | either | **yes** | **create** (forced): fully re-extracts and rewrites both payload and manifest. Only for iterating on this snapshot before it is committed as final — never use this to replace an already-committed, finalised snapshot; take a new snapshot id instead. |

If you need a new snapshot of current production data (not just to
reproduce this one), bump `SNAPSHOT_ID` in `_common.py` to a new
dated/versioned id (e.g. `ps-dataset-20261015-v002`) and run without
`--allow-overwrite` — that's a fresh "create", not an overwrite.

## Rules this tooling exists to enforce

- No credential value is ever printed, logged, or written to any file
  these scripts produce (manifests, schema files, stdout). Only *names*
  of missing required variables are printed, never values.
- `export_snapshot.py` uses a read-only database session
  (`conn.set_session(readonly=True)`) as a second line of defence beyond
  the credentials' own scope.
- `export_snapshot.py` fails immediately (non-zero exit, before
  connecting) if any required `SUPABASE_*` variable is missing — it must
  never silently fall back to another data source.
- **`prepare_dataset.py` must never import `psycopg2` or open a database
  connection.** This is a binding repository rule (see
  `governance/research-principles.md` principle 1), verified locally by
  AST static checks in `tests/test_dataset_pipeline.py` and enforced by
  code review (note: there is no GitHub Actions CI workflow running on
  push yet). Treat any change to `prepare_dataset.py` that touches
  connections or credentials as a rule violation to flag in review. If a
  future change genuinely needs production data, that data belongs in
  `export_snapshot.py` instead.
- Nothing under `experiments/`, `research/`, or `demo/` may import from
  this directory's database-connecting code; they consume only the
  versioned snapshots these scripts produce.
