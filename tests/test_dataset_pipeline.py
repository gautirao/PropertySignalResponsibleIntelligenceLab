"""Offline unit and guardrail tests for the Issue #2 dataset pipeline.

These tests never read `.env` and never connect to production Supabase.
They verify:
  1. Architectural isolation (only `tools/dataset/export_snapshot.py` imports DB
     drivers or references `SUPABASE_DB_*` environment variables).
  2. Session-level AND database-level read-only connection verification, SQL
     cohort predicate, and PII exclusions.
  3. Snapshot immutability (no `--allow-overwrite`, Git-HEAD finality guard),
     pre-preparation raw checksum verification, and fresh-clone reproducibility.
  4. Encrypted, access-controlled snapshot archive (`AES-256-GCM`, `0700`/`0600`
     permissions, tamper rejection, and offline `reproduce` restoration).
  5. Data transformations, unit normalisation, pseudonymisation, and target
     semantics (`advertised_price_paise`).
  6. Consistency across committed manifests, historical generator SHA
     (`2c9c207`), schemas, and data dictionary.
"""

import ast
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASET_TOOLS_DIR = REPO_ROOT / "tools" / "dataset"
if str(DATASET_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(DATASET_TOOLS_DIR))

import _common  # noqa: E402
import archive_snapshot  # noqa: E402
import export_snapshot  # noqa: E402
import prepare_dataset  # noqa: E402


DB_DRIVER_MODULES = {"psycopg2", "psycopg", "sqlalchemy", "asyncpg", "supabase"}
FORBIDDEN_COHORT_COLUMNS = [
    "contact_info",
    "contact_phone",
    "title",
    "description",
    "parsed_data",
    "created_by",
    "updated_by",
    "reviewed_by",
    "status_changed_by_actor_id",
    "rejection_reason",
    "status_reason_note",
    "rera_number",
    "khata_number",
    "property_tax_pid",
    "survey_number",
    "video_url",
]
FORBIDDEN_TARGET_NAMES = {
    "market_value",
    "property_value",
    "sale_price",
    "transaction_price",
}
FAKE_SUPABASE_ENV = {
    "SUPABASE_DB_HOST": "localhost",
    "SUPABASE_DB_PORT": "5432",
    "SUPABASE_DB_NAME": "postgres",
    "SUPABASE_DB_USER": "supabase_read_only_user",
    "SUPABASE_DB_PASSWORD": "test-only-placeholder",
}
HISTORICAL_GENERATOR_SHA = "2c9c207a18c825e177213b632469e9ed152f752d"


def _make_readonly_cursor(
    tx_ro: str = "on",
    role_flags=(False, False, False),
    bad_privilege_query: str | None = None,
):
    """Build a mock DB cursor answering verify_readonly_connection() queries."""
    cur = mock.MagicMock()
    last_result = {"val": None}

    def execute_side_effect(query, params=None):
        q = " ".join(str(query).split()).lower()
        if "show transaction_read_only" in q:
            last_result["val"] = (tx_ro,)
        elif "from pg_roles" in q:
            last_result["val"] = role_flags
        elif "has_table_privilege" in q:
            if bad_privilege_query and params and params[0] == bad_privilege_query[0] and params[1] == bad_privilege_query[1]:
                last_result["val"] = (True,)
            else:
                last_result["val"] = (False,)
        elif "has_schema_privilege" in q:
            if bad_privilege_query == ("public", "CREATE"):
                last_result["val"] = (True,)
            else:
                last_result["val"] = (False,)
        else:
            last_result["val"] = None

    cur.execute.side_effect = execute_side_effect
    cur.fetchone.side_effect = lambda: last_result["val"]
    return cur


class TestArchitectureAndSecurityGuardrails(unittest.TestCase):
    """Verify production-isolation, read-only SQL/roles, and secret-protection rules."""

    def test_only_exporter_imports_db_driver_or_reads_supabase_env(self) -> None:
        allowed_exporter = (DATASET_TOOLS_DIR / "export_snapshot.py").resolve()
        roots = [
            REPO_ROOT / "tools",
            REPO_ROOT / "experiments",
            REPO_ROOT / "research",
            REPO_ROOT / "demo",
        ]
        py_files = [
            path.resolve()
            for root in roots
            if root.exists()
            for path in root.rglob("*.py")
        ]
        self.assertIn(allowed_exporter, py_files)

        for path in py_files:
            if path == allowed_exporter:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top_module = alias.name.split(".")[0]
                        self.assertNotIn(
                            top_module,
                            DB_DRIVER_MODULES,
                            f"{path.relative_to(REPO_ROOT)} must not import {top_module}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top_module = node.module.split(".")[0]
                    self.assertNotIn(
                        top_module,
                        DB_DRIVER_MODULES,
                        f"{path.relative_to(REPO_ROOT)} must not import from {top_module}",
                    )
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn(
                        "SUPABASE_DB_",
                        node.value,
                        f"{path.relative_to(REPO_ROOT)} must not reference SUPABASE_DB_* credentials",
                    )

    def test_connect_read_only_enforces_ssl_and_db_level_readonly(self) -> None:
        mock_conn = mock.MagicMock()
        mock_conn.cursor.return_value = _make_readonly_cursor()
        with (
            mock.patch.dict(os.environ, FAKE_SUPABASE_ENV, clear=False),
            mock.patch.object(export_snapshot.psycopg2, "connect", return_value=mock_conn) as mock_connect,
        ):
            conn = export_snapshot.connect_read_only()

        self.assertIs(conn, mock_conn)
        mock_connect.assert_called_once_with(
            host="localhost",
            port="5432",
            dbname="postgres",
            user="supabase_read_only_user",
            password="test-only-placeholder",
            sslmode="require",
            connect_timeout=15,
        )
        mock_conn.set_session.assert_called_once_with(readonly=True, autocommit=True)

    def test_connect_read_only_fails_closed_on_write_or_admin_privileges(self) -> None:
        cases = [
            ("tx_off", _make_readonly_cursor(tx_ro="off")),
            ("superuser", _make_readonly_cursor(role_flags=(True, False, False))),
            ("table_insert", _make_readonly_cursor(bad_privilege_query=("public.property_listings", "INSERT"))),
            ("schema_create", _make_readonly_cursor(bad_privilege_query=("public", "CREATE"))),
        ]
        for label, cursor in cases:
            with self.subTest(case=label):
                mock_conn = mock.MagicMock()
                mock_conn.cursor.return_value = cursor
                with (
                    mock.patch.dict(os.environ, FAKE_SUPABASE_ENV, clear=False),
                    mock.patch.object(export_snapshot.psycopg2, "connect", return_value=mock_conn),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        export_snapshot.connect_read_only()
                self.assertEqual(ctx.exception.code, 1)
                mock_conn.close.assert_called_once()

    def test_cohort_sql_is_readonly_deterministic_and_excludes_pii(self) -> None:
        sql_lower = re.sub(r"\s+", " ", export_snapshot.COHORT_SQL).strip().lower()
        self.assertTrue(sql_lower.startswith("select "))

        for keyword in ("insert", "update", "delete", "drop", "alter", "create", "truncate", "grant"):
            self.assertNotRegex(sql_lower, rf"\b{keyword}\b")

        required_fragments = [
            "join areas a on pl.area_key = a.area_key",
            "join cities c on a.city_id = c.id",
            "lower(c.name) = 'bangalore'",
            "pl.listing_purpose = 'sale'",
            "pl.status = 'live'",
            "pl.archived_at is null",
            "pl.is_duplicate = false",
            "pl.is_valid = true",
            "pl.listing_family = 'residential'",
            "order by pl.id",
        ]
        for fragment in required_fragments:
            self.assertIn(fragment, sql_lower)

        for col in FORBIDDEN_COHORT_COLUMNS:
            self.assertNotRegex(sql_lower, rf"\b{col}\b")

    def test_gitignore_protects_secrets_and_payloads(self) -> None:
        ignored_paths = [
            ".env",
            ".env.local",
            "archive.csv.enc",
            f"data/raw/{_common.SNAPSHOT_ID}/payload/test.csv",
            f"data/processed/{_common.SNAPSHOT_ID}-processed/payload/test.csv",
        ]
        for rel in ignored_paths:
            res = subprocess.run(
                ["git", "check-ignore", "-q", rel],
                cwd=REPO_ROOT,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"{rel} must be gitignored")

        tracked_allowed = [
            ".env.example",
            f"data/raw/{_common.SNAPSHOT_ID}/manifest.yaml",
            f"data/processed/{_common.SNAPSHOT_ID}-processed/manifest.yaml",
        ]
        for rel in tracked_allowed:
            res = subprocess.run(
                ["git", "check-ignore", "-q", rel],
                cwd=REPO_ROOT,
                check=False,
            )
            self.assertEqual(res.returncode, 1, f"{rel} must not be gitignored")

    def test_no_secrets_in_tracked_files(self) -> None:
        tracked_output = subprocess.check_output(
            ["git", "ls-files"],
            cwd=REPO_ROOT,
            text=True,
        )
        tracked_files = [line.strip() for line in tracked_output.splitlines() if line.strip()]
        self.assertNotIn(".env", tracked_files)

        env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        for line in env_example.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, _, value = stripped.partition("=")
            self.assertTrue(
                key.startswith("SUPABASE_") or key.startswith("RESEARCH_SNAPSHOT_ARCHIVE_"),
                f"Unexpected key in .env.example: {key}",
            )
            self.assertEqual(value, "", f".env.example key {key} must have an empty placeholder")

        secret_patterns = [
            re.compile(r"postgres(?:ql)?://\S+:\S+@"),
            re.compile(r"eyJhbGci[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
            re.compile(r"SUPABASE_DB_PASSWORD[ \t]*=[ \t]*\S+"),
            re.compile(r"RESEARCH_SNAPSHOT_ARCHIVE_KEY[ \t]*=[ \t]*\S+"),
        ]
        for rel in tracked_files:
            if rel.startswith("tests/"):
                continue
            content = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="ignore")
            for pattern in secret_patterns:
                self.assertIsNone(
                    pattern.search(content),
                    f"Potential secret pattern {pattern.pattern} found in tracked file {rel}",
                )


class TestCommonHelpers(unittest.TestCase):
    """Verify shared checksum, manifest, dotenv, and snapshot-immutability helpers."""

    def test_sha256_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "sample.csv"
            payload = b"col1,col2\n1,2\n"
            file_path.write_bytes(payload)
            expected = hashlib.sha256(payload).hexdigest()
            self.assertEqual(_common.sha256_file(file_path), expected)

    def test_read_manifest_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            valid_manifest = Path(tmpdir) / "manifest.yaml"
            valid_manifest.write_text("payload:\n  sha256: abcdef123456\n", encoding="utf-8")
            self.assertEqual(_common.read_manifest_checksum(valid_manifest), "abcdef123456")

            missing_manifest = Path(tmpdir) / "bad_manifest.yaml"
            missing_manifest.write_text("snapshot_id: test\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                _common.read_manifest_checksum(missing_manifest)

    def test_snapshot_action_states_and_git_finality_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            manifest = base / "manifest.yaml"
            payload = base / "payload.csv"

            # Outside repo / not committed -> create
            self.assertEqual(_common.snapshot_action(manifest, payload), "create")

            # Manifest exists, payload missing -> reproduce
            manifest.write_text("sha256: deadbeef\n", encoding="utf-8")
            self.assertEqual(_common.snapshot_action(manifest, payload), "reproduce")

            # Manifest and payload both exist -> verify
            payload.write_text("x\n", encoding="utf-8")
            self.assertEqual(_common.snapshot_action(manifest, payload), "verify")

            # Finalised in Git HEAD -> refuse "create" even if manifest missing locally
            with mock.patch.object(_common, "is_finalised_in_git", return_value=True):
                missing_manifest = base / "missing_manifest.yaml"
                with self.assertRaises(RuntimeError):
                    _common.snapshot_action(missing_manifest, payload)

    def test_allow_overwrite_cli_flag_removed(self) -> None:
        for script_main in (export_snapshot.main, prepare_dataset.main):
            with (
                mock.patch.object(sys, "argv", ["script.py", "--allow-overwrite"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    script_main()
                self.assertNotEqual(ctx.exception.code, 0)


class TestEncryptedArchive(unittest.TestCase):
    """Verify AES-256-GCM snapshot archiving, permissions, and tamper rejection."""

    def test_store_verify_restore_roundtrip_and_tamper_detection(self) -> None:
        raw_key = base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            manifest = base / "manifest.yaml"
            payload = base / "payload" / "raw.csv"
            restored = base / "restored" / "raw.csv"
            archive_dir = base / "vault"
            payload.parent.mkdir(parents=True, exist_ok=True)
            payload.write_bytes(b"id,price_paise\r\n1,1500000000\r\n")
            sha = _common.sha256_file(payload)
            manifest.write_text(f"snapshot_id: snap-1\npayload:\n  sha256: {sha}\n", encoding="utf-8")

            enc_path = archive_snapshot.store_raw_snapshot(
                "snap-1", manifest, payload, archive_dir, raw_key
            )
            self.assertTrue(enc_path.exists())
            if os.name == "posix":
                self.assertEqual(os.stat(archive_dir).st_mode & 0o077, 0)
                self.assertEqual(os.stat(enc_path).st_mode & 0o077, 0)

            self.assertEqual(
                archive_snapshot.verify_raw_archive("snap-1", manifest, archive_dir, raw_key),
                sha,
            )

            # Second store call must not overwrite existing archive
            with contextlib.redirect_stdout(io.StringIO()):
                archive_snapshot.store_raw_snapshot("snap-1", manifest, payload, archive_dir, raw_key)

            # Restore to fresh path and verify owner-only permissions on POSIX
            archive_snapshot.restore_raw_snapshot("snap-1", manifest, restored, archive_dir, raw_key)
            self.assertEqual(restored.read_bytes(), payload.read_bytes())
            if os.name == "posix":
                self.assertEqual(os.stat(restored.parent).st_mode & 0o077, 0)
                self.assertEqual(os.stat(restored).st_mode & 0o077, 0)

            # Wrong AAD (mismatched snapshot_id) fails authentication
            with self.assertRaises(SystemExit):
                archive_snapshot.verify_raw_archive("snap-other", manifest, archive_dir, raw_key)

            # Tampered ciphertext fails authentication
            tampered = bytearray(enc_path.read_bytes())
            tampered[-1] ^= 0xFF
            enc_path.write_bytes(bytes(tampered))
            with self.assertRaises(SystemExit):
                archive_snapshot.verify_raw_archive("snap-1", manifest, archive_dir, raw_key)

    def test_archive_rejects_repo_path_and_open_permissions(self) -> None:
        with self.assertRaises(SystemExit):
            archive_snapshot.resolve_archive_dir(str(REPO_ROOT / "data" / "archive"))

        raw_key = base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            manifest = base / "manifest.yaml"
            payload = base / "raw.csv"
            missing_dir = base / "does-not-exist"
            payload.write_bytes(b"id\n1\n")
            sha = _common.sha256_file(payload)
            manifest.write_text(f"payload:\n  sha256: {sha}\n", encoding="utf-8")

            with self.assertRaises(SystemExit):
                archive_snapshot.verify_raw_archive("snap-missing", manifest, missing_dir, raw_key)
            with self.assertRaises(SystemExit):
                archive_snapshot.restore_raw_snapshot("snap-missing", manifest, base / "out.csv", missing_dir, raw_key)

            if os.name == "posix":
                archive_dir = base / "vault"
                enc_path = archive_snapshot.store_raw_snapshot(
                    "snap-perm", manifest, payload, archive_dir, raw_key
                )
                os.chmod(enc_path, 0o644)
                with self.assertRaises(SystemExit):
                    archive_snapshot.verify_raw_archive("snap-perm", manifest, archive_dir, raw_key)


class TestExporterOfflineStates(unittest.TestCase):
    """Verify exporter env checks, dotenv loading, and verify/reproduce paths offline."""

    def test_require_env_fails_without_leaking_other_env_values(self) -> None:
        canary = "CANARY_SECRET_VALUE_99"
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("SUPABASE_")}
        clean_env["SUPABASE_DB_PASSWORD"] = canary

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            with self.assertRaises(SystemExit) as ctx:
                export_snapshot.require_env("SUPABASE_DB_HOST")

        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("SUPABASE_DB_HOST", stderr_buf.getvalue())
        self.assertNotIn(canary, stderr_buf.getvalue())
        self.assertNotIn(canary, stdout_buf.getvalue())

    def test_load_dotenv_if_present_filters_allowed_keys_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text(
                "# Comment line\n"
                "\n"
                "SUPABASE_DB_HOST='db.example.local'\n"
                'RESEARCH_SNAPSHOT_ARCHIVE_DIR="/tmp/vault"\n'
                "UNRELATED_KEY=should_not_load\n"
                "SUPABASE_DB_PORT=9999\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"SUPABASE_DB_PORT": "5432"}, clear=True):
                export_snapshot.load_dotenv_if_present(env_file)
                self.assertEqual(os.environ["SUPABASE_DB_HOST"], "db.example.local")
                self.assertEqual(os.environ["RESEARCH_SNAPSHOT_ARCHIVE_DIR"], "/tmp/vault")
                self.assertEqual(os.environ["SUPABASE_DB_PORT"], "5432")
                self.assertNotIn("UNRELATED_KEY", os.environ)

    def test_verify_and_reproduce_modes_including_archive_restore(self) -> None:
        raw_key = base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            manifest = base / "manifest.yaml"
            payload = base / "payload" / "raw.csv"
            archive_dir = base / "external_vault"
            payload.parent.mkdir(parents=True, exist_ok=True)

            export_snapshot.write_payload_csv(payload, ["id", "price_paise"], [("1", "1000000")])
            expected_sha = _common.sha256_file(payload)
            manifest_text = f"snapshot_id: {_common.SNAPSHOT_ID}\npayload:\n  sha256: {expected_sha}\n"
            manifest.write_text(manifest_text, encoding="utf-8")

            # 1. Verify success
            with (
                mock.patch.object(export_snapshot, "REPO_ROOT", base),
                mock.patch.object(export_snapshot, "MANIFEST_PATH", manifest),
                mock.patch.object(export_snapshot, "PAYLOAD_PATH", payload),
                mock.patch.object(export_snapshot, "run_extraction") as mock_extract,
                mock.patch.object(sys, "argv", ["export_snapshot.py"]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                export_snapshot.main()
            mock_extract.assert_not_called()
            self.assertEqual(manifest.read_text(encoding="utf-8"), manifest_text)

            # 2. Reproduce prefers encrypted archive when configured (zero DB calls)
            archive_snapshot.store_raw_snapshot(
                _common.SNAPSHOT_ID, manifest, payload, archive_dir, raw_key
            )
            payload.unlink()
            archive_env = {
                "RESEARCH_SNAPSHOT_ARCHIVE_DIR": str(archive_dir),
                "RESEARCH_SNAPSHOT_ARCHIVE_KEY": raw_key,
            }
            with (
                mock.patch.dict(os.environ, archive_env, clear=True),
                mock.patch.object(export_snapshot, "REPO_ROOT", base),
                mock.patch.object(export_snapshot, "MANIFEST_PATH", manifest),
                mock.patch.object(export_snapshot, "PAYLOAD_PATH", payload),
                mock.patch.object(export_snapshot, "run_extraction") as mock_extract,
                mock.patch.object(sys, "argv", ["export_snapshot.py", "--env-file", str(base / "no.env")]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                export_snapshot.main()
            mock_extract.assert_not_called()
            self.assertTrue(payload.exists())
            self.assertEqual(_common.sha256_file(payload), expected_sha)
            if os.name == "posix":
                self.assertEqual(os.stat(payload.parent).st_mode & 0o077, 0)
                self.assertEqual(os.stat(payload).st_mode & 0o077, 0)

            # 3. Verify detects corrupted payload without overwriting
            payload.write_text("corrupted\n", encoding="utf-8")
            with (
                mock.patch.object(export_snapshot, "REPO_ROOT", base),
                mock.patch.object(export_snapshot, "MANIFEST_PATH", manifest),
                mock.patch.object(export_snapshot, "PAYLOAD_PATH", payload),
                mock.patch.object(sys, "argv", ["export_snapshot.py"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    export_snapshot.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(payload.read_text(encoding="utf-8"), "corrupted\n")

            # 4. Fallback DB reproduce succeeds when archive absent and extraction matches checksum
            payload.unlink()
            with (
                mock.patch.dict(os.environ, FAKE_SUPABASE_ENV, clear=True),
                mock.patch.object(export_snapshot, "REPO_ROOT", base),
                mock.patch.object(export_snapshot, "MANIFEST_PATH", manifest),
                mock.patch.object(export_snapshot, "PAYLOAD_PATH", payload),
                mock.patch.object(
                    export_snapshot,
                    "run_extraction",
                    return_value=(["id", "price_paise"], [("1", "1000000")]),
                ),
                mock.patch.object(sys, "argv", ["export_snapshot.py", "--env-file", str(base / "no.env")]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                export_snapshot.main()
            self.assertTrue(payload.exists())
            self.assertEqual(_common.sha256_file(payload), expected_sha)
            self.assertEqual(manifest.read_text(encoding="utf-8"), manifest_text)

            # 5. Fallback DB reproduce fails loudly on checksum mismatch and cleans up .tmp
            payload.unlink()
            with (
                mock.patch.dict(os.environ, FAKE_SUPABASE_ENV, clear=True),
                mock.patch.object(export_snapshot, "REPO_ROOT", base),
                mock.patch.object(export_snapshot, "MANIFEST_PATH", manifest),
                mock.patch.object(export_snapshot, "PAYLOAD_PATH", payload),
                mock.patch.object(
                    export_snapshot,
                    "run_extraction",
                    return_value=(["id", "price_paise"], [("1", "9999999")]),
                ),
                mock.patch.object(sys, "argv", ["export_snapshot.py", "--env-file", str(base / "no.env")]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    export_snapshot.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertFalse(payload.exists())
            self.assertFalse(payload.with_suffix(".tmp").exists())
            self.assertEqual(manifest.read_text(encoding="utf-8"), manifest_text)


class TestPrepareDatasetTransformations(unittest.TestCase):
    """Verify preparation logic, raw checksum check, unit conversion, and immutability."""

    def test_research_id_pseudonymisation(self) -> None:
        rid1 = prepare_dataset.research_id("row-abc-123")
        rid1_again = prepare_dataset.research_id("row-abc-123")
        rid2 = prepare_dataset.research_id("row-abc-124")
        self.assertEqual(rid1, rid1_again)
        self.assertEqual(len(rid1), 16)
        self.assertRegex(rid1, r"^[0-9a-f]{16}$")
        self.assertNotEqual(rid1, rid2)

    def test_built_area_to_sqft(self) -> None:
        self.assertEqual(
            prepare_dataset.built_area_to_sqft({"built_area": 1200, "built_area_unit": "sqft"}),
            1200.0,
        )
        self.assertAlmostEqual(
            prepare_dataset.built_area_to_sqft({"built_area": 100, "built_area_unit": "sqm"}),
            100.0 * prepare_dataset.SQM_TO_SQFT,
            places=6,
        )
        self.assertIsNone(
            prepare_dataset.built_area_to_sqft({"built_area": float("nan"), "built_area_unit": "sqft"})
        )
        with self.assertRaises(ValueError):
            prepare_dataset.built_area_to_sqft({"built_area": 1200, "built_area_unit": float("nan")})
        with self.assertRaises(ValueError):
            prepare_dataset.built_area_to_sqft({"built_area": 1200, "built_area_unit": "acres"})

    def test_build_processed_contract(self) -> None:
        raw = pd.DataFrame(
            [
                {
                    "id": "uuid-1",
                    "listing_number": 101,
                    "property_type": "apartment",
                    "listing_family": "RESIDENTIAL",
                    "price_status": "NUMERIC",
                    "price_paise": 1500000000,
                    "built_area": 1200.0,
                    "built_area_unit": "sqft",
                    "bedrooms": 2,
                    "bathrooms": 2.0,
                    "property_age": "1-5 years",
                    "facing": "east",
                    "latitude": 12.9715987,
                    "longitude": 77.5945627,
                    "area_key": "indiranagar",
                    "canonical_area_name": "Indiranagar",
                    "canonical_city_name": "Bangalore",
                    "area_label": "Indiranagar 100ft Rd",
                    "seller_type": "dealer",
                    "trust_tier": "D",
                    "created_at": "2026-07-02T20:27:06.444759+00:00",
                    "updated_at": "2026-07-02T21:00:00+00:00",
                },
                {
                    "id": "uuid-2",
                    "listing_number": 102,
                    "property_type": "villa",
                    "listing_family": "RESIDENTIAL",
                    "price_status": "NUMERIC",
                    "price_paise": 3500000000,
                    "built_area": 200.0,
                    "built_area_unit": "sqm",
                    "bedrooms": 4,
                    "bathrooms": None,
                    "property_age": None,
                    "facing": None,
                    "latitude": 12.9351929,
                    "longitude": 77.6244807,
                    "area_key": "koramangala",
                    "canonical_area_name": "Koramangala",
                    "canonical_city_name": "Bangalore",
                    "area_label": "Koramangala 4th Block",
                    "seller_type": "dealer",
                    "trust_tier": "D",
                    "created_at": "2026-07-02T20:27:06.444759+00:00",
                    "updated_at": "2026-07-02T21:05:00+00:00",
                },
                {
                    "id": "uuid-3-null-price",
                    "listing_number": 103,
                    "property_type": "apartment",
                    "listing_family": "RESIDENTIAL",
                    "price_status": "NUMERIC",
                    "price_paise": None,
                    "built_area": 1000.0,
                    "built_area_unit": "sqft",
                    "bedrooms": 2,
                    "bathrooms": 2.0,
                    "property_age": None,
                    "facing": None,
                    "latitude": 12.98,
                    "longitude": 77.75,
                    "area_key": "whitefield",
                    "canonical_area_name": "Whitefield",
                    "canonical_city_name": "Bangalore",
                    "area_label": "Whitefield",
                    "seller_type": "dealer",
                    "trust_tier": "D",
                    "created_at": "2026-07-02T20:27:06.444759+00:00",
                    "updated_at": "2026-07-02T21:10:00+00:00",
                },
                {
                    "id": "uuid-4-on-request",
                    "listing_number": 104,
                    "property_type": "house",
                    "listing_family": "RESIDENTIAL",
                    "price_status": "ON_REQUEST",
                    "price_paise": 2000000000,
                    "built_area": 1500.0,
                    "built_area_unit": "sqft",
                    "bedrooms": 3,
                    "bathrooms": 3.0,
                    "property_age": None,
                    "facing": None,
                    "latitude": 13.02,
                    "longitude": 77.57,
                    "area_key": "hebbal",
                    "canonical_area_name": "Hebbal",
                    "canonical_city_name": "Bangalore",
                    "area_label": "Hebbal",
                    "seller_type": "dealer",
                    "trust_tier": "D",
                    "created_at": "2026-07-02T20:27:06.444759+00:00",
                    "updated_at": "2026-07-02T21:15:00+00:00",
                },
            ]
        )

        processed, dropped = prepare_dataset.build_processed(raw)
        self.assertEqual(len(processed), 2)
        self.assertEqual(len(dropped), 2)
        self.assertEqual(list(processed.columns), prepare_dataset.PROCESSED_COLUMNS)
        self.assertTrue(FORBIDDEN_TARGET_NAMES.isdisjoint(set(processed.columns)))
        for raw_only_col in ("id", "listing_number", "area_label", "latitude", "longitude"):
            self.assertNotIn(raw_only_col, processed.columns)

        self.assertEqual(str(processed["advertised_price_paise"].dtype), "int64")
        self.assertTrue(processed["research_id"].is_monotonic_increasing)

        by_type = processed.set_index("property_type")
        self.assertAlmostEqual(by_type.loc["apartment", "latitude_rounded"], 12.97)
        self.assertAlmostEqual(by_type.loc["apartment", "longitude_rounded"], 77.59)
        self.assertAlmostEqual(
            by_type.loc["villa", "built_area_sqft"],
            200.0 * prepare_dataset.SQM_TO_SQFT,
            places=5,
        )

    def test_prepare_verifies_raw_checksum_and_reproduce_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            raw_manifest = base / "raw_manifest.yaml"
            raw_csv = base / "raw.csv"
            processed_csv = base / "processed" / "out.csv"
            manifest = base / "manifest.yaml"

            raw_df = pd.DataFrame(
                [
                    {
                        "id": "uuid-1",
                        "listing_number": 101,
                        "property_type": "apartment",
                        "listing_family": "RESIDENTIAL",
                        "price_status": "NUMERIC",
                        "price_paise": 1500000000,
                        "built_area": 1200.0,
                        "built_area_unit": "sqft",
                        "bedrooms": 2,
                        "bathrooms": 2.0,
                        "property_age": "1-5 years",
                        "facing": "east",
                        "latitude": 12.9715987,
                        "longitude": 77.5945627,
                        "area_key": "indiranagar",
                        "canonical_area_name": "Indiranagar",
                        "canonical_city_name": "Bangalore",
                        "seller_type": "dealer",
                        "trust_tier": "D",
                        "created_at": "2026-07-02T20:27:06.444759+00:00",
                        "updated_at": "2026-07-02T21:00:00+00:00",
                    }
                ]
            )
            raw_df.to_csv(raw_csv, index=False, lineterminator="\n")
            raw_sha = _common.sha256_file(raw_csv)
            raw_manifest.write_text(f"snapshot_id: test\npayload:\n  sha256: {raw_sha}\n", encoding="utf-8")

            expected_df, _ = prepare_dataset.build_processed(pd.read_csv(raw_csv, dtype={"id": str}))
            processed_csv.parent.mkdir(parents=True, exist_ok=True)
            expected_df.to_csv(processed_csv, index=False, lineterminator="\n")
            expected_sha = _common.sha256_file(processed_csv)
            manifest_text = f"processed_id: test\npayload:\n  sha256: {expected_sha}\n"
            manifest.write_text(manifest_text, encoding="utf-8")

            # 1. Verify success
            with (
                mock.patch.object(prepare_dataset, "REPO_ROOT", base),
                mock.patch.object(prepare_dataset, "RAW_MANIFEST", raw_manifest),
                mock.patch.object(prepare_dataset, "RAW_PAYLOAD", raw_csv),
                mock.patch.object(prepare_dataset, "PROCESSED_PAYLOAD", processed_csv),
                mock.patch.object(prepare_dataset, "MANIFEST_PATH", manifest),
                mock.patch.object(sys, "argv", ["prepare_dataset.py"]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                prepare_dataset.main()

            # 2. Reproduce when payload missing
            processed_csv.unlink()
            with (
                mock.patch.object(prepare_dataset, "REPO_ROOT", base),
                mock.patch.object(prepare_dataset, "RAW_MANIFEST", raw_manifest),
                mock.patch.object(prepare_dataset, "RAW_PAYLOAD", raw_csv),
                mock.patch.object(prepare_dataset, "PROCESSED_PAYLOAD", processed_csv),
                mock.patch.object(prepare_dataset, "MANIFEST_PATH", manifest),
                mock.patch.object(sys, "argv", ["prepare_dataset.py"]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                prepare_dataset.main()
            self.assertTrue(processed_csv.exists())
            self.assertEqual(_common.sha256_file(processed_csv), expected_sha)
            self.assertEqual(manifest.read_text(encoding="utf-8"), manifest_text)
            if os.name == "posix":
                self.assertEqual(os.stat(processed_csv.parent).st_mode & 0o077, 0)
                self.assertEqual(os.stat(processed_csv).st_mode & 0o077, 0)

            # 3. Raw input checksum mismatch aborts preparation before reading CSV
            processed_csv.unlink()
            raw_manifest.write_text("snapshot_id: test\npayload:\n  sha256: 0000badrawsha\n", encoding="utf-8")
            with (
                mock.patch.object(prepare_dataset, "REPO_ROOT", base),
                mock.patch.object(prepare_dataset, "RAW_MANIFEST", raw_manifest),
                mock.patch.object(prepare_dataset, "RAW_PAYLOAD", raw_csv),
                mock.patch.object(prepare_dataset, "PROCESSED_PAYLOAD", processed_csv),
                mock.patch.object(prepare_dataset, "MANIFEST_PATH", manifest),
                mock.patch.object(sys, "argv", ["prepare_dataset.py"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    prepare_dataset.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertFalse(processed_csv.exists())

            # 4. Reproduce fails on processed checksum mismatch and cleans up .tmp
            raw_manifest.write_text(f"snapshot_id: test\npayload:\n  sha256: {raw_sha}\n", encoding="utf-8")
            manifest.write_text("processed_id: test\npayload:\n  sha256: 0000deadbeef\n", encoding="utf-8")
            with (
                mock.patch.object(prepare_dataset, "REPO_ROOT", base),
                mock.patch.object(prepare_dataset, "RAW_MANIFEST", raw_manifest),
                mock.patch.object(prepare_dataset, "RAW_PAYLOAD", raw_csv),
                mock.patch.object(prepare_dataset, "PROCESSED_PAYLOAD", processed_csv),
                mock.patch.object(prepare_dataset, "MANIFEST_PATH", manifest),
                mock.patch.object(sys, "argv", ["prepare_dataset.py"]),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    prepare_dataset.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertFalse(processed_csv.exists())
            self.assertFalse(processed_csv.with_suffix(".tmp").exists())


class TestCommittedArtefactConsistency(unittest.TestCase):
    """Verify committed manifests, historical generator SHA, schemas, and dictionary agree."""

    def test_manifests_record_historical_generator_commit_sha(self) -> None:
        is_ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", HISTORICAL_GENERATOR_SHA, "HEAD"],
            cwd=REPO_ROOT,
            check=False,
        )
        self.assertEqual(is_ancestor.returncode, 0)

        for manifest_path in (export_snapshot.MANIFEST_PATH, prepare_dataset.MANIFEST_PATH):
            text = manifest_path.read_text(encoding="utf-8")
            match = re.search(r"code_commit_sha:\s*([0-9a-f]{40})", text)
            self.assertIsNotNone(match, f"Missing code_commit_sha in {manifest_path}")
            self.assertEqual(match.group(1), HISTORICAL_GENERATOR_SHA)

    def test_committed_manifests_schemas_and_data_dictionary_align(self) -> None:
        raw_schema = json.loads(
            (export_snapshot.SNAPSHOT_DIR / "schema.json").read_text(encoding="utf-8")
        )
        raw_manifest = export_snapshot.MANIFEST_PATH.read_text(encoding="utf-8")
        self.assertEqual(len(raw_schema["fields"]), 39)
        self.assertIn("row_count: 1737", raw_manifest)
        self.assertIn("field_count: 39", raw_manifest)

        proc_schema = json.loads(
            (prepare_dataset.PROCESSED_DIR / "schema.json").read_text(encoding="utf-8")
        )
        proc_manifest = prepare_dataset.MANIFEST_PATH.read_text(encoding="utf-8")
        schema_fields = [f["name"] for f in proc_schema["fields"]]
        self.assertEqual(schema_fields, prepare_dataset.PROCESSED_COLUMNS)
        self.assertEqual(proc_schema["row_count"], 1735)
        self.assertIn("raw_row_count: 1737", proc_manifest)
        self.assertIn("dropped_missing_price_target: 2", proc_manifest)
        self.assertIn("processed_row_count: 1735", proc_manifest)
        self.assertIn("processed_field_count: 19", proc_manifest)

        data_dict = (REPO_ROOT / "governance" / "data-dictionary-v1.md").read_text(encoding="utf-8")
        for col in prepare_dataset.PROCESSED_COLUMNS:
            self.assertIn(f"`{col}`", data_dict)


if __name__ == "__main__":
    unittest.main()
