# tools/dataset/

The dedicated, minimal export/preparation tooling for issue #2. This is
the **only** place in this repository permitted to hold a production
database connection or production credentials — see
`governance/research-principles.md` (principle 1) and the top-level
`README.md`'s production-connection boundary.

## The two scripts, and why they're separate

```text
export_snapshot.py   → the ONLY script with production DB access.
                        Enforces SSL + session-level AND database-level
                        read-only permissions, fails loudly if SUPABASE_*
                        env vars are missing, writes data/raw/<snapshot>/
                        and nothing else. In `reproduce` mode, restores
                        from the encrypted archive first (zero DB access).

archive_snapshot.py  → NO production DB access, ever. Seals/verifies/
                        restores `data/raw/<snapshot>/` CSV payloads in
                        an owner-only (0700/0600) AES-256-GCM encrypted
                        directory outside the repository working tree.

prepare_dataset.py   → NO production DB access, ever. Verifies the raw
                        snapshot's SHA-256 against its manifest before
                        reading, and writes data/processed/<snapshot>/.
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
# 1. preserve / verify raw snapshot in encrypted 0700/0600 archive (outside repo)
python3 tools/dataset/archive_snapshot.py store
python3 tools/dataset/archive_snapshot.py verify

# 2. dedicated export/restore — restores from encrypted archive first when
#    configured; live DB path requires a read-only SUPABASE_DB_USER role
python3 tools/dataset/export_snapshot.py

# 3. preparation — verifies raw input SHA-256 first, no credentials needed
python3 tools/dataset/prepare_dataset.py

# 4. offline guardrail and transformation tests (also run in GitHub Actions CI)
python3 -m unittest discover -s tests -v
```

### Expected outputs

- When payloads already exist locally (`verify` mode):
  - `export_snapshot.py`: `Snapshot 'ps-dataset-20260930-v001' already taken; existing payload checksum matches the committed manifest. Nothing to do.`
  - `prepare_dataset.py`: `Processed dataset 'ps-dataset-20260930-v001-processed' already built; existing payload checksum matches the committed manifest. Nothing to do.`
- On a fresh clone (`reproduce` mode, payloads absent, encrypted archive configured):
  - `export_snapshot.py`: `Restored payload for snapshot 'ps-dataset-20260930-v001' from encrypted archive; matches committed manifest checksum. Installed at data/raw/ps-dataset-20260930-v001/payload/property_listings_bangalore_residential_sale.csv. No production DB connection opened.`
  - `prepare_dataset.py`: `Reproduced payload for 'ps-dataset-20260930-v001-processed' matches the committed manifest checksum; installed at data/processed/ps-dataset-20260930-v001-processed/payload/bangalore_residential_sale_processed.csv.`
- Offline tests: `Ran 21 tests ... OK`.

## Snapshots are immutable — but still reproducible from a fresh clone

A taken snapshot is a fixed, versioned artefact — see
`data/raw/README.md` and `research/experiment-conventions.md` ("never
reuse a dataset version for a different snapshot"). Both scripts decide
what to do based on what already exists for the current snapshot id (see
`snapshot_action` in `_common.py`):

| Manifest exists? | Payload exists? | Finalised in Git `HEAD`? | Action |
|---|---|---|---|
| no | — | no | **create**: fresh extraction, writes payload + manifest. |
| no | — | **yes** | **error**: refuses to recreate/overwrite a finalised snapshot; bump `SNAPSHOT_ID` instead. |
| yes | yes | — | **verify**: checks the existing payload's sha256 against the committed manifest. Matches → prints and exits cleanly, nothing written. Mismatch → hard error; neither file is touched. |
| yes | no | — | **reproduce**: normal fresh-clone state. `export_snapshot.py` restores from the encrypted archive first (zero DB access); otherwise re-extracts to a temp file and installs only if its sha256 matches the committed manifest. `prepare_dataset.py` verifies the raw input sha256 first, then rebuilds and installs only on exact checksum match. Manifests are never rewritten. |

`--allow-overwrite` has been removed. Historical generator commit
`2c9c207a18c825e177213b632469e9ed152f752d` produced the `v001` manifests;
subsequent commits harden immutability, encrypted archiving, DB-role
verification, and CI without altering the frozen `v001` datasets.

If you need a new snapshot of current production data (not just to
reproduce this one), bump `SNAPSHOT_ID` in `_common.py` to a new
dated/versioned id (e.g. `ps-dataset-20261015-v002`) and run without
`--allow-overwrite` — that's a fresh "create", not an overwrite.

## Rules this tooling exists to enforce

- No credential value is ever printed, logged, or written to any file
  these scripts produce (manifests, schema files, stdout). Only *names*
  of missing required variables are printed, never values.
- `export_snapshot.py` enforces both a read-only database session
  (`conn.set_session(readonly=True, autocommit=True)`) and database-level
  read-only role verification (`verify_readonly_connection()` fails closed
  if `SUPABASE_DB_USER` holds `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE`/`CREATE`
  or admin privileges). Historical note: `v001` (`2026-09-30`) used
  session-level `readonly=True` over `postgres`; new DB runs require a
  read-only role such as `supabase_read_only_user`.
- `export_snapshot.py` fails immediately (non-zero exit, before
  connecting) if any required `SUPABASE_*` variable is missing — it must
  never silently fall back to another data source.
- **`prepare_dataset.py` and `archive_snapshot.py` must never import
  `psycopg2` or reference `SUPABASE_DB_*` credentials.** This is a
  binding repository rule verified locally and in GitHub Actions CI
  (`.github/workflows/ci.yml`) by AST static checks in
  `tests/test_dataset_pipeline.py`.
- Nothing under `experiments/`, `research/`, or `demo/` may import from
  this directory's database-connecting code; they consume only the
  versioned snapshots these scripts produce.
