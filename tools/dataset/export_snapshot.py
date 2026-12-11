#!/usr/bin/env python3
"""Dedicated, read-only export of the Bangalore residential-for-sale cohort
from the PropertySignal production Supabase/PostgreSQL database.

This is the ONLY code in this repository permitted to hold a production
database connection or production credentials. It does no cleaning,
feature engineering, or modelling — it extracts a cohort, writes it to a
versioned `data/raw/` snapshot, and stops. See `tools/dataset/README.md`
and `governance/research-principles.md` (principle 1) for the boundary
this script exists to enforce.

Run:
    python3 tools/dataset/export_snapshot.py

Requires SUPABASE_DB_HOST, SUPABASE_DB_PORT, SUPABASE_DB_NAME,
SUPABASE_DB_USER, SUPABASE_DB_PASSWORD in the environment (e.g. from a
repository-root `.env`, loaded by the caller or by `--env-file`) when
creating a new snapshot or reproducing without an encrypted archive.
`SUPABASE_DB_USER` must be a database-level read-only role. Never prints
credential values.
"""
import argparse
import csv
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg2

from _common import (
    REPO_ROOT,
    SNAPSHOT_ID,
    enforce_private_file,
    ensure_private_dir,
    get_git_sha,
    load_dotenv_keys,
    read_manifest_checksum,
    sha256_file,
    snapshot_action,
)
from archive_snapshot import (
    ARCHIVE_ENV_VARS,
    archive_path_for,
    resolve_archive_dir,
    restore_raw_snapshot,
)

SNAPSHOT_DIR = REPO_ROOT / "data" / "raw" / SNAPSHOT_ID
PAYLOAD_PATH = SNAPSHOT_DIR / "payload" / "property_listings_bangalore_residential_sale.csv"
MANIFEST_PATH = SNAPSHOT_DIR / "manifest.yaml"

REQUIRED_ENV_VARS = [
    "SUPABASE_DB_HOST",
    "SUPABASE_DB_PORT",
    "SUPABASE_DB_NAME",
    "SUPABASE_DB_USER",
    "SUPABASE_DB_PASSWORD",
]
ALLOWED_ENV_VARS = set(REQUIRED_ENV_VARS) | set(ARCHIVE_ENV_VARS)

# Bangalore residential-for-sale cohort, per issue #2 PLAN_REVIEW:
# canonical city = Bangalore via property_listings.area_key -> areas -> cities,
# status='LIVE', archived_at IS NULL, is_duplicate=false, is_valid=true,
# listing_purpose='sale', listing_family='RESIDENTIAL'.
COHORT_SQL = """
    select
        pl.id,
        pl.listing_number,
        pl.property_type,
        pl.listing_family,
        pl.listing_purpose,
        pl.status,
        pl.is_valid,
        pl.is_duplicate,
        pl.archived_at,
        pl.price,
        pl.price_unit,
        pl.price_paise,
        pl.price_status,
        pl.built_area,
        pl.built_area_unit,
        pl.area_sqft,
        pl.super_built_area,
        pl.super_built_area_unit,
        pl.bedrooms,
        pl.bathrooms,
        pl.floor_number,
        pl.total_floors,
        pl.property_age,
        pl.facing,
        pl.furnishing_status,
        pl.latitude,
        pl.longitude,
        pl.area_key,
        pl.area_label,
        a.name as canonical_area_name,
        c.name as canonical_city_name,
        pl.seller_type,
        pl.trust_tier,
        pl.quality_score,
        pl.created_at,
        pl.updated_at,
        pl.first_published_at,
        pl.last_live_at,
        pl.status_changed_at
    from property_listings pl
    join areas a on pl.area_key = a.area_key
    join cities c on a.city_id = c.id
    where lower(c.name) = 'bangalore'
      and pl.listing_purpose = 'sale'
      and pl.status = 'LIVE'
      and pl.archived_at is null
      and pl.is_duplicate = false
      and pl.is_valid = true
      and pl.listing_family = 'RESIDENTIAL'
    order by pl.id
"""

# Explicitly NOT selected, and must never be added without a documented
# research purpose and a matching Data Card update (see issue #2):
# contact_info, contact_phone, title, description, parsed_data,
# created_by, updated_by, reviewed_by, status_changed_by_actor_id,
# rejection_reason, status_reason_note, rera_number, khata_number,
# property_tax_pid, survey_number, video_url, search_vector, geog, boundary.


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"ERROR: required environment variable {name} is not set. "
            "Export aborted; no connection was attempted with partial credentials.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def load_dotenv_if_present(env_file: Path) -> None:
    load_dotenv_keys(env_file, ALLOWED_ENV_VARS)


def verify_readonly_connection(conn) -> None:
    """Fail closed unless both session-level and database-level access are read-only."""
    cur = conn.cursor()
    try:
        cur.execute("show transaction_read_only")
        tx_ro = cur.fetchone()
        if not tx_ro or str(tx_ro[0]).lower() != "on":
            raise RuntimeError("Database session failed to enter transaction_read_only=on.")

        cur.execute(
            """
            select
                rolsuper,
                rolcreaterole,
                rolcreatedb
            from pg_roles
            where rolname = current_user
            """
        )
        role_flags = cur.fetchone()
        if not role_flags:
            raise RuntimeError("Unable to inspect current_user privileges in pg_roles.")
        if any(bool(flag) for flag in role_flags):
            raise RuntimeError(
                "Connected role holds elevated admin privileges (super/createrole/createdb); "
                "use a dedicated read-only database role."
            )

        cur.execute(
            """
            select n.nspname || '.' || c.relname
            from pg_class c
            join pg_namespace n on n.oid = c.relnamespace
            where c.relkind in ('r', 'p', 'v', 'm', 'f')
              and n.nspname not in ('pg_catalog', 'information_schema')
              and n.nspname not like 'pg_toast%'
              and has_table_privilege(current_user, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
            limit 1
            """
        )
        writable_table = cur.fetchone()
        if writable_table:
            raise RuntimeError(
                f"Connected role holds database-level write privilege on {writable_table[0]}; "
                "use a read-only database role (e.g. supabase_read_only_user)."
            )

        cur.execute(
            """
            select nspname
            from pg_namespace
            where nspname not in ('pg_catalog', 'information_schema')
              and nspname not like 'pg_temp%'
              and nspname not like 'pg_toast%'
              and has_schema_privilege(current_user, oid, 'CREATE')
            limit 1
            """
        )
        creatable_schema = cur.fetchone()
        if creatable_schema:
            raise RuntimeError(
                f"Connected role holds CREATE privilege on schema {creatable_schema[0]}; "
                "use a read-only database role."
            )

        cur.execute("select has_database_privilege(current_user, current_database(), 'CREATE')")
        db_create = cur.fetchone()
        if db_create and bool(db_create[0]):
            raise RuntimeError(
                "Connected role holds CREATE privilege on current_database(); "
                "use a read-only database role."
            )
    finally:
        cur.close()


def connect_read_only():
    conn = psycopg2.connect(
        host=require_env("SUPABASE_DB_HOST"),
        port=require_env("SUPABASE_DB_PORT"),
        dbname=require_env("SUPABASE_DB_NAME"),
        user=require_env("SUPABASE_DB_USER"),
        password=require_env("SUPABASE_DB_PASSWORD"),
        sslmode="require",
        connect_timeout=15,
    )
    # Belt-and-braces: reject any write attempted through this connection at
    # the database session level AND verify the role itself is read-only.
    conn.set_session(readonly=True, autocommit=True)
    try:
        verify_readonly_connection(conn)
    except RuntimeError as exc:
        conn.close()
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    return conn


def run_extraction():
    conn = connect_read_only()
    try:
        cur = conn.cursor()
        try:
            cur.execute(COHORT_SQL)
            columns = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
        finally:
            cur.close()
    finally:
        conn.close()
    return columns, rows


def write_payload_csv(path: Path, columns, rows) -> None:
    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        writer.writerows(rows)
    enforce_private_file(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        default=str(REPO_ROOT / ".env"),
        help="Path to a .env file to load SUPABASE_* / archive variables from (default: repo-root .env). Never committed.",
    )
    args = parser.parse_args()

    try:
        action = snapshot_action(MANIFEST_PATH, PAYLOAD_PATH)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    if action == "verify":
        actual = sha256_file(PAYLOAD_PATH)
        recorded = read_manifest_checksum(MANIFEST_PATH)
        if actual == recorded:
            print(
                f"Snapshot '{SNAPSHOT_ID}' already taken; existing payload checksum "
                "matches the committed manifest. Nothing to do."
            )
            return
        print(
            f"ERROR: {PAYLOAD_PATH} exists but its sha256 ({actual}) does not match "
            f"the checksum recorded in {MANIFEST_PATH} ({recorded}). The local payload "
            "may be corrupted or stale — delete it and re-run to reproduce it from "
            "the committed manifest, or investigate before proceeding. This script "
            "will not silently overwrite a mismatched payload.",
            file=sys.stderr,
        )
        sys.exit(1)

    load_dotenv_if_present(Path(args.env_file))

    if action == "reproduce":
        # Prefer the encrypted, access-controlled snapshot archive so
        # reproduction does not depend on mutable production DB state.
        raw_archive_dir = os.environ.get("RESEARCH_SNAPSHOT_ARCHIVE_DIR")
        raw_archive_key = os.environ.get("RESEARCH_SNAPSHOT_ARCHIVE_KEY")
        if raw_archive_dir and raw_archive_key:
            archive_dir = resolve_archive_dir(raw_archive_dir)
            if archive_path_for(archive_dir, SNAPSHOT_ID).exists():
                restore_raw_snapshot(
                    SNAPSHOT_ID,
                    MANIFEST_PATH,
                    PAYLOAD_PATH,
                    archive_dir,
                    raw_archive_key,
                )
                print(
                    f"Restored payload for snapshot '{SNAPSHOT_ID}' from encrypted archive; "
                    f"matches committed manifest checksum. Installed at "
                    f"{PAYLOAD_PATH.relative_to(REPO_ROOT)}. No production DB connection opened."
                )
                return

        for var in REQUIRED_ENV_VARS:
            require_env(var)  # fail loudly before connecting if anything is missing

        # Fallback: regenerate to a temp path and only install if it reproduces
        # the exact committed checksum — never rewrite the manifest here.
        columns, rows = run_extraction()
        tmp_path = PAYLOAD_PATH.with_suffix(".tmp")
        write_payload_csv(tmp_path, columns, rows)
        actual = sha256_file(tmp_path)
        recorded = read_manifest_checksum(MANIFEST_PATH)
        if actual != recorded:
            tmp_path.unlink()
            print(
                f"ERROR: re-extracting snapshot '{SNAPSHOT_ID}' from production today "
                f"produced a payload with sha256 {actual}, which does not match the "
                f"checksum committed in {MANIFEST_PATH} ({recorded}). Production data "
                "has changed since this snapshot was taken, so it can no longer be "
                "reproduced from production; restore from the encrypted archive or "
                "take a new snapshot id.",
                file=sys.stderr,
            )
            sys.exit(1)
        tmp_path.replace(PAYLOAD_PATH)
        print(
            f"Reproduced payload for snapshot '{SNAPSHOT_ID}' matches the committed "
            f"manifest checksum; installed at {PAYLOAD_PATH.relative_to(REPO_ROOT)}."
        )
        print("No credential values were printed.")
        return

    for var in REQUIRED_ENV_VARS:
        require_env(var)  # fail loudly before connecting if anything is missing

    # action == "create": no manifest exists on disk or in Git HEAD.
    extracted_at = datetime.now(timezone.utc)
    columns, rows = run_extraction()
    write_payload_csv(PAYLOAD_PATH, columns, rows)

    checksum = sha256_file(PAYLOAD_PATH)
    row_count = len(rows)
    field_count = len(columns)

    manifest = f"""# Auto-generated by tools/dataset/export_snapshot.py — do not hand-edit values.
snapshot_id: {SNAPSHOT_ID}
source:
  system: PropertySignal production Supabase/PostgreSQL
  tables:
    - public.property_listings
    - public.areas
    - public.cities
  connection: read-only (conn.set_session(readonly=True))
extraction:
  extracted_at_utc: "{extracted_at.isoformat()}"
  code_commit_sha: {get_git_sha()}
cohort:
  description: Bangalore residential listings for sale (LIVE, non-duplicate, valid, non-archived)
  predicate: >
    canonical city = Bangalore via property_listings.area_key -> areas -> cities,
    listing_purpose = 'sale', status = 'LIVE', archived_at IS NULL,
    is_duplicate = false, is_valid = true, listing_family = 'RESIDENTIAL'
  row_count: {row_count}
  field_count: {field_count}
payload:
  path: payload/property_listings_bangalore_residential_sale.csv
  format: csv
  sha256: {checksum}
exclusions:
  note: >
    contact_info, contact_phone, title, description, parsed_data, all actor/reviewer
    ids, rejection/status free text, rera_number, khata_number, property_tax_pid,
    survey_number, video_url, search_vector, geog, boundary are intentionally not
    selected by this export. See tools/dataset/export_snapshot.py COHORT_SQL comment.
"""
    MANIFEST_PATH.write_text(manifest, encoding="utf-8")

    print(f"Wrote {row_count} rows x {field_count} fields to {PAYLOAD_PATH.relative_to(REPO_ROOT)}")
    print(f"Manifest: {MANIFEST_PATH.relative_to(REPO_ROOT)}")
    print("No credential values were printed.")


if __name__ == "__main__":
    main()
