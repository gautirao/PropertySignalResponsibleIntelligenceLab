# Data Card v1 — ps-dataset-20260930-v001

**Dataset:** `ps-dataset-20260930-v001` (raw) →
`ps-dataset-20260930-v001-processed` (processed, modelling-ready).
**Created:** 2026-09-30. **Owner:** this lab (issue #2).
**Row timestamp coverage:** `2026-07-02T20:27:06.444759Z` (`created_at`) to
`2026-07-03T02:06:00.911357Z` (`updated_at`).
**Companion documents:** `governance/data-dictionary-v1.md` (field-level
detail), `reports/ps-dataset-20260930-v001-profiling.md` (the profiling
evidence this card's claims are based on).

## 1. What this is

A snapshot of **Bangalore residential listings for sale**, extracted
read-only from the PropertySignal production Supabase/PostgreSQL database
on 2026-09-30, via the dedicated exporter
(`tools/dataset/export_snapshot.py`) — the only code in this repository
permitted to connect to production. See
`data/raw/ps-dataset-20260930-v001/manifest.yaml` for the exact
extraction timestamp, code commit SHA, and payload checksum.

- Raw rows: 1,737 (39 fields).
- Processed (modelling-ready) rows: 1,735 (19 fields; 2 rows dropped — see §5).
- Source tables: `public.property_listings`, `public.areas`,
  `public.cities`.
- Cohort predicate: canonical city = Bangalore (via
  `property_listings.area_key -> areas -> cities`),
  `listing_family = 'RESIDENTIAL'`, `listing_purpose = 'sale'`,
  `status = 'LIVE'`, `archived_at IS NULL`, `is_duplicate = false`,
  `is_valid = true`.

## 2. Provenance

Production Supabase/PostgreSQL → read-only, credentialed extraction
(`tools/dataset/export_snapshot.py`) → versioned raw snapshot
(`data/raw/ps-dataset-20260930-v001/`) → local, no-DB-access preparation
(`tools/dataset/prepare_dataset.py`) → versioned processed dataset
(`data/processed/ps-dataset-20260930-v001-processed/`). No step after the
export script ever touches production again. See the top-level
`README.md`'s production-connection boundary and
`governance/research-principles.md` principle 1.

**Historical generator SHA vs. subsequent pipeline hardening:**
- **Historical generator SHA (`2c9c207a18c825e177213b632469e9ed152f752d`):**
  exact commit of `tools/dataset/{_common,export_snapshot,prepare_dataset}.py`
  that generated the immutable `v001` raw/processed payloads and `manifest.yaml`
  files on `2026-09-30`. Both `manifest.yaml` files and both SHA-256 digests
  remain unchanged.
- **Subsequent hardening (post-`2c9c207`):** added the AES-256-GCM
  encrypted snapshot archive (`tools/dataset/archive_snapshot.py`) so
  `v001` reproduction no longer depends on mutable production data,
  removed `--allow-overwrite` with a Git-HEAD finality guard, added
  pre-preparation raw SHA-256 verification, added database-level read-only
  role verification, and added offline GitHub Actions CI
  (`.github/workflows/ci.yml`).

## 3. Research methodology & design decisions

Following **Datasheets for Datasets** [1] and **Data Cards** [2], this
dataset is treated as a first-class research artefact whose design
decisions are documented before any model is trained:

1. **Empirical profiling before cohort freeze.** Rather than assuming schema
   columns were populated as named, we profiled the live database first
   (`reports/ps-dataset-20260930-v001-profiling.md`). This prevented silent
   errors such as selecting `area_sqft` (100% null for residential listings
   in this cohort) instead of `built_area`, or assuming `listing_family`
   contained legacy NULLs in this slice.
2. **Strict production-DB isolation boundary.** Only
   `tools/dataset/export_snapshot.py` connects to Supabase, using
   `sslmode="require"`, `conn.set_session(readonly=True, autocommit=True)`,
   and `verify_readonly_connection()` (which checks `SHOW transaction_read_only = on`,
   `pg_roles`, `has_table_privilege`, and `has_schema_privilege` and fails
   closed if `SUPABASE_DB_USER` holds any write or DDL grant). Historical
   note: the `2026-09-30` `v001` extraction used session-level
   `readonly=True` over `.env`'s `postgres` role (catalog inspection
   later showed `postgres` holds DB-level write grants while
   `supabase_read_only_user` is `SELECT`-only). `prepare_dataset.py`,
   `archive_snapshot.py`, and all downstream code never connect to
   production, verified both locally and in offline GitHub Actions CI
   (`.github/workflows/ci.yml`).
3. **Immutable yet archive-reproducible snapshots.** Sensitive CSV
   payloads are gitignored (`data/**/payload/`), while `manifest.yaml` and
   `schema.json` are tracked. `--allow-overwrite` has been removed and
   `tools/dataset/_common.py`'s `snapshot_action()` blocks recreating any
   manifest committed in Git `HEAD`. `prepare_dataset.py` verifies the
   raw CSV SHA-256 against `data/raw/.../manifest.yaml` before reading,
   and `export_snapshot.py` restores `v001` offline from the owner-only
   (`0700`/`0600`) AES-256-GCM encrypted archive
   (`tools/dataset/archive_snapshot.py`) first so reproduction does not
   depend on mutable production data.
4. **Counted exclusion over silent imputation.** Two raw rows have
   `price_status = 'NUMERIC'` with `price_paise IS NULL`. They are dropped
   deterministically and counted in the processed manifest (`dropped_missing_price_target: 2`)
   rather than silently imputed or filtered without auditability.
5. **Relational geography and unit normalisation.** Canonical
   `area_key -> areas -> cities` joins replace noisy free-text `area_label`
   strings, and `built_area` is normalised to `built_area_sqft` (converting
   the single `sqm` row at `1 sqm = 10.7639104167 sqft`).
6. **Quarantine of non-predictive provenance columns.** Constant or
   bulk-load columns (`seller_type`, `trust_tier`, `created_at`,
   `updated_at`) are prefixed with `provenance_` so downstream researchers
   do not mistake ingestion artefacts for organic predictive features.

## 4. Intended uses

- MSc Applied AI coursework and PropertySignal-internal learning: baseline
  price-style modelling, explainability, counterfactuals, fairness
  auditing, neuro-symbolic rule checking, and OOD/safety experiments
  against a real-feeling (but not production-served) listing dataset.
- Studying *advertised* price behaviour and its relationship to listing
  attributes — not studying market value.

## 5. Prohibited / non-intended uses

- Generating real valuations, lending decisions, or legal advice for any
  actual buyer, seller, lender, or lawyer.
- Feeding directly into a production PropertySignal feature without a
  separate, explicit review process outside this repository.
- Treating `advertised_price_paise` as market value, transaction price,
  or sale price (see §6).
- Inferring protected characteristics from `canonical_area_key` /
  `canonical_area_name` or coordinates — see
  `governance/research-principles.md` principle 4.
- Drawing conclusions about **how listings arrive over time**,
  **seller-type effects**, or **trust-tier effects** from this snapshot —
  see §8; the load process makes these artefacts of ingestion, not signal.
- Re-identifying a listing or seller from `research_id`,
  `latitude_rounded`/`longitude_rounded`, or any combination of retained
  fields — see §7 and §8.

## 6. Target semantics

The target column is **`advertised_price_paise`**: the listing's
advertised/asking price, in paise, as stored in
`property_listings.price_paise`. It is deliberately **not** named
`market_value`, `property_value`, `sale_price`, or `transaction_price`.

> **`advertised_price_paise` ≠ verified completed transaction price.**
> This dataset contains no authoritative record of what any property
> actually sold for. It records what the listing asked for. Treat any
> model trained on this target as predicting *asking* price, and label
> every downstream chart, report, or claim accordingly.

In **hedonic pricing theory** [6], property price decomposes into
implicit marginal prices of structural and locational attributes under
market-clearing equilibrium. However, **housing search and bargaining
microstructure** [7] shows that asking prices reflect seller strategic
anchoring, negotiation headroom, and dealer pricing heuristics rather
than realised transaction prices. Confusing asking price with market
value is a **construct-validity** mismatch [8]: a model can achieve low
prediction error against `advertised_price_paise` while remaining
unvalidated for transaction valuation.

Two raw rows had `price_status = 'NUMERIC'` with `price_paise IS NULL` —
a data-quality inconsistency, not a legitimate "price on request" case
(see profiling report §6). They were excluded from the processed dataset
rather than imputed; the exclusion is counted in
`data/processed/ps-dataset-20260930-v001-processed/manifest.yaml`.

## 7. Fields, data minimisation & privacy analysis

Full field-by-field documentation is in
`governance/data-dictionary-v1.md`. Summary of what was deliberately
excluded and why:

- **Direct identifiers**, never extracted at all: `contact_info`,
  `contact_phone`, names, `title`, `description`, `parsed_data`, all
  actor/reviewer ids, free-text rejection/status notes, `rera_number`,
  `khata_number`, `property_tax_pid`, `survey_number`, `video_url`.
- **Production keys** (`id`, `listing_number`) are in the raw snapshot
  only (for traceability) and replaced in the processed dataset by a
  pseudonymous `research_id` (`sha256(id)[:16]`). This is pseudonymisation,
  not anonymisation: `research_id` is not reversible back to the
  production id from the processed dataset alone, but anyone who already
  holds production ids can recompute the same hash and re-link a row —
  it prevents casual/accidental linkage, not linkage by someone with the
  source data.
- **Exact coordinates as quasi-identifiers** [4]: the raw
  snapshot (gitignored, not distributed) carries exact `latitude`/
  `longitude`; the processed dataset carries only `latitude_rounded`/
  `longitude_rounded` (2 decimal places, ~1.11 km grid at Bangalore's
  ~13°N latitude), and `canonical_area_key`/`canonical_area_name` is the
  documented primary location signal. Even with coarsening, combining
  area, property type, `built_area_sqft`, `bedrooms`, and
  `advertised_price_paise` can yield small equivalence classes ($k$ near 1)
  in sparse Areas — therefore this dataset is **minimised and
  pseudonymous, NOT anonymous**.
- **Always-null-for-this-cohort fields** (`area_sqft`, `super_built_area`,
  `floor_number`, `total_floors`, `furnishing_status`, `quality_score`)
  are documented as absent, not silently dropped as if evaluated and
  found unnecessary.
- **Enrichment tables** (`listing_amenities`, `listing_location_features`,
  `listing_pois`, `listing_verification_dimension`,
  `listing_residential_unit_details`) have **zero** rows for this cohort —
  genuinely unavailable in the current production data for this cohort,
  not a scope decision. Re-check when preparing a future snapshot; this
  may change as PropertySignal's data improves.

## 8. Empirical findings, known biases & limitations

**Cohort composition & distributions (`N = 1,735` processed rows across 312 distinct canonical Areas):**
- **Property types:** `apartment` = 1,587 (91.5%), `villa` = 76 (4.4%),
  `house` = 72 (4.1%).
- **Advertised price (INR, derived from `advertised_price_paise`):**
  min ₹21,69,441; median ₹1,31,25,373; mean ₹1,87,92,815; max ₹70,00,00,000.
- **Built area (`built_area_sqft`):** min 106.0 sqft; median 1,272.0 sqft;
  mean 1,548.31 sqft; max 17,157.67 sqft (0% missing).

**Provenance & representativeness caveat (load-bearing):**
Separating measured database evidence from interpretation and unknown
upstream lineage (§7 of the profiling report):

- **Measured database facts:** All 1,737 residential-cohort rows share a
  single `created_at` timestamp (`2026-07-02T20:27:06.444759Z`);
  `updated_at` has 359 distinct values through `2026-07-03T02:06:00.911357Z`;
  `first_published_at`, `last_live_at`, `status_changed_at`, and
  `quality_score` are `NULL` for 100% of rows; `seller_type` is `'dealer'`
  and `trust_tier` is `'D'` for 100% of rows; `raw_post_id` is `NULL`
  across all 8,086 `property_listings` rows and `public.raw_posts` has 0
  rows.
- **Interpretation:** The Bangalore residential-for-sale cohort was
  inserted into `property_listings` in a single batch load rather than
  created one-by-one over time.
- **Unverified upstream provenance:** Original external portal/feed
  sources, true pre-insertion listing creation dates, and the exact job
  that produced the post-insert `updated_at` timestamps cannot be
  verified from the database tables alone.

Concretely:

- The dataset is a genuine production extract — not synthetic, not a
  fixture — but its temporal, seller-type, and trust-tier values are
  artefacts of ingestion, not a sample of organic listing behaviour.
- Any "listing volume over time," "seller-type effect," or "trust-tier
  effect" claim drawn from this snapshot would describe ingestion
  metadata rather than the real market, and must be labelled
  **speculation, not evidence** (see `governance/research-principles.md`
  principle 8).
- **Unverified external representativeness:** Area coverage spans 312 of
  497 canonical Bangalore Areas (no single Area exceeds ~5.7%; 185
  canonical Bangalore Areas have 0 rows), `91.5%` of rows are apartments
  (`0` residential plots/land), `100%` are `dealer` listings (`0` owner or
  builder listings), and the canonical-Area inner join selects only rows
  with `area_key IS NOT NULL`. External representativeness against
  Bangalore's overall housing stock or property registration records is
  **unverified**.
- **Missingness [5]:** Meaningful missingness remains in the processed
  dataset: `property_age` 53.72% null (932/1,735), `facing` 39.02% null
  (677/1,735), `bathrooms` 33.66% null (584/1,735). The underlying
  missing-data mechanism (MCAR, MAR, or MNAR [5]) is **untested in
  Issue #2**. Issue #3 EDA can test against MCAR using observed
  covariates, whereas distinguishing MAR from MNAR is unidentifiable
  from observed snapshot data alone without external audit data [5].
  Models trained on this data must handle these nulls explicitly (e.g.
  missingness indicators) rather than silently imputing zero.
- **De-identified is not anonymous.** Rounded coordinates plus canonical
  Area plus `built_area_sqft`/bedrooms/bathrooms can still be a narrow
  enough combination to be distinguishing for a specific listing in a
  sparse Area — this dataset should be handled with the same care as
  other sensitive research data (see R11 in
  `governance/risk-register.md`), not described as anonymous.

## 9. Reproducibility commands, expected outputs & experimental evidence

Given Python `3.11.15` (`.python-version`) and a local gitignored `.env`
containing `RESEARCH_SNAPSHOT_ARCHIVE_DIR` / `RESEARCH_SNAPSHOT_ARCHIVE_KEY`
(for encrypted archive restoration) and/or read-only `SUPABASE_DB_*`
credentials (for new snapshots only):

```bash
# 1. Install pinned environment
pip install -r tools/dataset/requirements.txt

# 2. Preserve/verify raw snapshot in owner-only (0700/0600) encrypted archive
python3 tools/dataset/archive_snapshot.py store
python3 tools/dataset/archive_snapshot.py verify

# 3. Verify or reproduce raw snapshot (archive-first, no DB needed when archived)
python3 tools/dataset/export_snapshot.py

# 4. Verify raw input SHA-256 and prepare/verify processed dataset (no DB access)
python3 tools/dataset/prepare_dataset.py

# 5. Run offline guardrail and transformation unit tests (also run in GitHub Actions CI)
python3 -m unittest discover -s tests -v
```

**Expected outputs:**
- *When local payloads already exist (`verify` mode):*
  - `export_snapshot.py`: `Snapshot 'ps-dataset-20260930-v001' already taken; existing payload checksum matches the committed manifest. Nothing to do.`
  - `prepare_dataset.py`: `Processed dataset 'ps-dataset-20260930-v001-processed' already built; existing payload checksum matches the committed manifest. Nothing to do.`
- *After a fresh `git clone` (`reproduce` mode, payloads absent, encrypted archive configured):*
  - `export_snapshot.py`: `Restored payload for snapshot 'ps-dataset-20260930-v001' from encrypted archive; matches committed manifest checksum. Installed at data/raw/ps-dataset-20260930-v001/payload/property_listings_bangalore_residential_sale.csv. No production DB connection opened.`
  - `prepare_dataset.py`: `Reproduced payload for 'ps-dataset-20260930-v001-processed' matches the committed manifest checksum; installed at data/processed/ps-dataset-20260930-v001-processed/payload/bangalore_residential_sale_processed.csv.`
- *Unit tests:* `Ran 21 tests ... OK`.

**Actual experimental evidence (verified on `issue-2-research-dataset`):**
- Historical `2026-09-30` extraction produced `1,737 rows x 39 fields`
  (SHA-256 `a34117d4296fd83090cfd8647e86e278fc98b07e76ae764ce1d7b3fb3177d60f`)
  and `prepare_dataset.py` produced `1,735 rows x 19 fields` (2 dropped
  null-price rows; SHA-256
  `384f48d29e69e7646ae364de0ff2f77457262e5fa38d9e9d0f68977af67b67ae`).
- Both committed manifests preserve historical generator commit
  `2c9c207a18c825e177213b632469e9ed152f752d` unchanged.
- `archive_snapshot.py store` and `verify` sealed the raw snapshot in an
  owner-only (`0700`/`0600`) AES-256-GCM archive outside the repo, and
  offline `reproduce` restored both raw and processed CSVs byte-for-byte
  with zero production DB connection.
- Calling `export_snapshot.connect_read_only()` against `.env`'s `postgres`
  role fails closed (`SystemExit(1)`) because `postgres` holds DB-level
  write/admin privileges, confirming the new DB-level read-only guard.
- Offline test suite (`tests/test_dataset_pipeline.py`) passed `21 / 21`
  tests via both `unittest` and `pytest`, and runs on GitHub Actions CI
  (`.github/workflows/ci.yml`).

## 10. Academic concepts & references

- [1] Timnit Gebru, Jamie Morgenstern, Briana Vecchione, Jennifer Wortman Vaughan, Hanna Wallach, Hal Daumé III, and Kate Crawford. 2021. Datasheets for Datasets. *Commun. ACM* 64, 12 (December 2021), 86–92. `https://doi.org/10.1145/3458723`
- [2] Mahima Pushkarna, Andrew Zaldivar, and Oddur Kjartansson. 2022. Data Cards: Purposeful and Transparent Dataset Documentation for Responsible AI. In *Proc. ACM FAccT '22*, 1776–1826. `https://doi.org/10.1145/3531146.3533231`
- [3] Nithya Sambasivan, Shivani Kapania, Hannah Highfill, Diana Akrong, Praveen Paritosh, and Lora M. Aroyo. 2021. "Everyone wants to do the model work, not the data work": Data Cascades in High-Stakes AI. In *Proc. ACM CHI '21*, Article 39. `https://doi.org/10.1145/3411764.3445518`
- [4] Latanya Sweeney. 2002. k-Anonymity: A Model for Protecting Privacy. *Int. J. Uncertain. Fuzziness Knowl.-Based Syst.* 10, 5 (October 2002), 557–570. `https://doi.org/10.1142/S0218488502001648`
- [5] Donald B. Rubin. 1976. Inference and Missing Data. *Biometrika* 63, 3 (December 1976), 581–592. `https://doi.org/10.1093/biomet/63.3.581`
- [6] Sherwin Rosen. 1974. Hedonic Prices and Implicit Markets: Product Differentiation in Pure Competition. *J. Polit. Econ.* 82, 1 (January–February 1974), 34–55. `https://doi.org/10.1086/260169`
- [7] Lu Han and William C. Strange. 2015. The Microstructure of Housing Markets: Search, Bargaining, and Brokerage. In *Handbook of Regional and Urban Economics*, Vol. 5, 813–886. `https://doi.org/10.1016/B978-0-444-59531-7.00013-2`
- [8] Abigail Z. Jacobs and Hanna Wallach. 2021. Measurement and Fairness. In *Proc. ACM FAccT '21*, 375–385. `https://doi.org/10.1145/3442188.3445901`
- [9] Joelle Pineau, Philippe Vincent-Lamarre, Koustuv Sinha, Vincent Larivière, Alina Beygelzimer, Florence d'Alché-Buc, Emily Fox, and Hugo Larochelle. 2021. Improving Reproducibility in Machine Learning Research (A Report from the NeurIPS 2019 Reproducibility Program). *J. Mach. Learn. Res.* 22, 164 (2021), 1–20. `https://jmlr.org/papers/v22/20-303.html`

## 11. What I learned

### In plain English: how this pipeline works and why it is built this way

Think of the production database like a live hospital records room: you do
not let researchers run experiments inside the records room itself. Instead,
one locked, read-only "export window" (`export_snapshot.py`, verifying
database-level read-only permissions) copies out a dated, fixed slice of
Bangalore residential-for-sale listings—leaving out phone numbers, names,
and free-text descriptions—and seals it with a SHA-256 fingerprint
(`manifest.yaml`) plus an AES-256-GCM encrypted backup outside the public
repo (`archive_snapshot.py`). A second, completely offline script
(`prepare_dataset.py`) verifies that raw fingerprint, cleans units, rounds
coordinates to a ~1.1 km grid, replaces database IDs with hashed
`research_id`s, drops 2 rows with contradictory missing prices, and seals
the modelling-ready CSV. Every future experiment reads only that sealed
local file, never touching production.

### Core dataset lessons

- **A dataset's provenance can contradict its own metadata.** `price_status`
  claiming `'NUMERIC'` while `price_paise` is NULL, and a `created_at`
  column that looks organic but is a single bulk-load timestamp, are both
  cases where trusting a field's *name* instead of checking its *actual
  distribution* would have silently produced a misleading dataset.
  Profiling before freezing a cohort isn't a formality — it's what caught
  both.
- **Representativeness is a claim, not a property.** This dataset is real
  production data, correctly extracted and minimised, and *still* not
  representative of organic listing behaviour, because of how it got into
  the database in the first place. "Real data" and "representative data"
  are different claims, and conflating them would have let a
  seller-type or timing "finding" through that was actually about the
  import script.
- **De-identification and minimisation are not the same as anonymisation.**
  Removing `contact_info`/`contact_phone`/names and coarsening coordinates
  materially reduces risk, but the combination of rounded location +
  structural attributes can still narrow to a small set of real listings.
  Calling this "anonymous" would have been a false comfort; calling it
  "minimised, still sensitive" is the honest claim.
- **Missingness has to be looked at before it's designed around.**
  `area_sqft` being 100% null for residential listings (while
  `built_area` is 100% populated) wasn't guessable from the schema alone
  — the schema has both columns and nothing tells you which one is
  actually used for which property family without querying real data.
- **A policy boundary is stronger when backed by automated checks.**
  Separating the export step from the preparation step is a binding
  repository rule. Backing it with offline AST/unit tests
  (`tests/test_dataset_pipeline.py`), GitHub Actions CI
  (`.github/workflows/ci.yml`), and database-level read-only role
  verification (`verify_readonly_connection()`) turns policy into a
  repeatable mechanical control.
- **Reproducibility needs a counted, not silent, definition of "dropped."**
  The 2-row price anomaly could have been silently filtered by a `dropna()`
  and nobody would have noticed. Recording the count in the manifest and
  the reason in this card is what makes the 1,737 → 1,735 transition
  auditable instead of just a smaller number appearing later.

### Relevance to the MSc Applied AI research paper

- **Preventing Data Cascades [3]:** The bulk-load discovery, zero-coverage
  enrichment tables, and contradictory price rows provide concrete
  empirical evidence for the dissertation's data-centric AI methodology
  section, showing how upstream data work prevents invalid downstream
  claims.
- **Construct validity & target framing:** Explicitly separating
  `advertised_price_paise` from completed transaction price grounds the
  paper's problem formulation in hedonic pricing and housing-microstructure
  literature [6, 7, 8].
- **Fixed benchmark for Issues #3–#17:** Freezing `ps-dataset-20260930-v001-processed`
  (and preserving it in an encrypted vault [9]) gives every subsequent
  experiment (EDA, baseline ML, SHAP/local XAI, counterfactual recourse,
  explanation robustness, neuro-symbolic rules, synthetic fairness, and
  OOD safety) a shared, bit-exact, auditable input—and pre-registers the
  external-validity boundaries that must appear in the dissertation's
  limitations section.

### Relevance to future PropertySignal applications

- **Product UI honesty:** Any future PropertySignal price-guidance feature
  built on listing data must label outputs as *estimated asking-price
  benchmarks* (with uncertainty intervals), never as "verified market
  valuations" or "transaction prices."
- **Production-analytics decoupling:** The read-only snapshot pattern
  demonstrates how PropertySignal can run ML R&D and model audits safely
  without risking production database load, latency, or credential sprawl.
- **Upstream ingestion quality gates:** Profiling surfaced real data gaps
  (`price_status='NUMERIC'` with null `price_paise`, unpopulated
  `listing_residential_unit_details` and POI enrichment tables) that
  PropertySignal's ingestion pipeline can validate and surface before
  building user-facing intelligence features.
- **Missingness-aware product UX:** With 33.7% missing `bathrooms` and
  53.7% missing `property_age`, future PropertySignal models should expose
  missingness indicators and lower confidence rather than silently imputing
  defaults.
