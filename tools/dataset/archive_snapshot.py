#!/usr/bin/env python3
"""Encrypted, access-controlled snapshot archive for raw research snapshots.

Preserves finalised `data/raw/` CSV payloads outside the Git repository using
AES-256-GCM authenticated encryption so reproduction does not depend on mutable
production database state.

This script has NO production database access and never references `SUPABASE_*`
credentials.

Run:
    python3 tools/dataset/archive_snapshot.py store
    python3 tools/dataset/archive_snapshot.py verify
    python3 tools/dataset/archive_snapshot.py restore
"""
import argparse
import base64
import binascii
import os
import stat
import sys
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from _common import (
    REPO_ROOT,
    SNAPSHOT_ID,
    load_dotenv_keys,
    read_manifest_checksum,
    sha256_file,
)

ARCHIVE_ENV_VARS = (
    "RESEARCH_SNAPSHOT_ARCHIVE_DIR",
    "RESEARCH_SNAPSHOT_ARCHIVE_KEY",
)
MAGIC_HEADER = b"PSENC1\n"
NONCE_BYTES = 12


def _require_archive_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"ERROR: required environment variable {name} is not set.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def resolve_archive_dir(raw_dir_str: str) -> Path:
    archive_dir = Path(raw_dir_str).expanduser().resolve()
    repo_root = REPO_ROOT.resolve()
    if archive_dir.is_relative_to(repo_root):
        raise SystemExit(
            "ERROR: RESEARCH_SNAPSHOT_ARCHIVE_DIR must point outside the repository "
            "working tree so encrypted payloads are never placed inside the public repo."
        )
    return archive_dir


def decode_archive_key(raw_key: str) -> bytes:
    try:
        key = base64.urlsafe_b64decode(raw_key.strip().encode("ascii"))
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise SystemExit(
            "ERROR: RESEARCH_SNAPSHOT_ARCHIVE_KEY must be valid base64 encoding 32 bytes."
        ) from exc
    if len(key) != 32:
        raise SystemExit(
            f"ERROR: RESEARCH_SNAPSHOT_ARCHIVE_KEY must decode to 32 bytes (got {len(key)})."
        )
    return key


def _check_private_mode(path: Path, label: str) -> None:
    if os.name != "posix":
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise SystemExit(
            f"ERROR: {label} '{path}' has overly permissive mode {oct(mode)}; "
            "expected owner-only permissions (0o700 directory, 0o600 file)."
        )


def archive_path_for(archive_dir: Path, snapshot_id: str) -> Path:
    return archive_dir / f"{snapshot_id}.csv.enc"


def _aad_for(snapshot_id: str, expected_sha256: str) -> bytes:
    return f"{snapshot_id}:{expected_sha256}".encode("utf-8")


def _decrypt_to_bytes(enc_path: Path, archive_dir: Path, snapshot_id: str, expected_sha256: str, raw_key: str) -> bytes:
    if not archive_dir.exists():
        raise SystemExit(f"ERROR: archive directory not found at {archive_dir}.")
    _check_private_mode(archive_dir, "archive directory")
    if not enc_path.exists():
        raise SystemExit(f"ERROR: encrypted archive not found at {enc_path}.")
    _check_private_mode(enc_path, "encrypted archive file")

    blob = enc_path.read_bytes()
    min_len = len(MAGIC_HEADER) + NONCE_BYTES + 16
    if not blob.startswith(MAGIC_HEADER) or len(blob) < min_len:
        raise SystemExit(f"ERROR: encrypted archive {enc_path} has invalid format.")

    nonce = blob[len(MAGIC_HEADER) : len(MAGIC_HEADER) + NONCE_BYTES]
    ciphertext = blob[len(MAGIC_HEADER) + NONCE_BYTES :]
    aesgcm = AESGCM(decode_archive_key(raw_key))
    try:
        return aesgcm.decrypt(nonce, ciphertext, _aad_for(snapshot_id, expected_sha256))
    except InvalidTag as exc:
        raise SystemExit(
            f"ERROR: encrypted archive {enc_path} failed authentication/decryption "
            "(wrong key, corrupted ciphertext, or mismatched snapshot metadata)."
        ) from exc


def store_raw_snapshot(
    snapshot_id: str,
    manifest_path: Path,
    payload_path: Path,
    archive_dir: Path,
    raw_key: str,
) -> Path:
    if not manifest_path.exists():
        raise SystemExit(f"ERROR: raw manifest not found at {manifest_path}.")
    if not payload_path.exists():
        raise SystemExit(f"ERROR: raw payload not found at {payload_path}.")

    expected_sha = read_manifest_checksum(manifest_path)
    actual_sha = sha256_file(payload_path)
    if actual_sha != expected_sha:
        raise SystemExit(
            f"ERROR: raw payload sha256 ({actual_sha}) does not match committed "
            f"manifest ({expected_sha}); refusing to archive unverified payload."
        )

    archive_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(archive_dir, 0o700)
    _check_private_mode(archive_dir, "archive directory")

    enc_path = archive_path_for(archive_dir, snapshot_id)
    if enc_path.exists():
        verify_raw_archive(snapshot_id, manifest_path, archive_dir, raw_key)
        print(f"Encrypted archive '{enc_path}' already exists and verified cleanly; nothing overwritten.")
        return enc_path

    key = decode_archive_key(raw_key)
    nonce = os.urandom(NONCE_BYTES)
    plaintext = payload_path.read_bytes()
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, _aad_for(snapshot_id, expected_sha))

    tmp_path = enc_path.with_suffix(".enc.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(MAGIC_HEADER + nonce + ciphertext)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    if os.name == "posix":
        os.chmod(tmp_path, 0o600)
    tmp_path.replace(enc_path)
    return enc_path


def verify_raw_archive(
    snapshot_id: str,
    manifest_path: Path,
    archive_dir: Path,
    raw_key: str,
) -> str:
    if not manifest_path.exists():
        raise SystemExit(f"ERROR: raw manifest not found at {manifest_path}.")
    expected_sha = read_manifest_checksum(manifest_path)
    enc_path = archive_path_for(archive_dir, snapshot_id)
    plaintext = _decrypt_to_bytes(enc_path, archive_dir, snapshot_id, expected_sha, raw_key)

    import hashlib

    actual_sha = hashlib.sha256(plaintext).hexdigest()
    if actual_sha != expected_sha:
        raise SystemExit(
            f"ERROR: decrypted archive sha256 ({actual_sha}) does not match "
            f"committed manifest ({expected_sha})."
        )
    return actual_sha


def restore_raw_snapshot(
    snapshot_id: str,
    manifest_path: Path,
    payload_path: Path,
    archive_dir: Path,
    raw_key: str,
) -> Path:
    if not manifest_path.exists():
        raise SystemExit(f"ERROR: raw manifest not found at {manifest_path}.")
    expected_sha = read_manifest_checksum(manifest_path)
    enc_path = archive_path_for(archive_dir, snapshot_id)
    plaintext = _decrypt_to_bytes(enc_path, archive_dir, snapshot_id, expected_sha, raw_key)

    payload_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = payload_path.with_suffix(".tmp")
    tmp_path.write_bytes(plaintext)
    actual_sha = sha256_file(tmp_path)
    if actual_sha != expected_sha:
        tmp_path.unlink(missing_ok=True)
        raise SystemExit(
            f"ERROR: restored payload sha256 ({actual_sha}) does not match "
            f"committed manifest ({expected_sha})."
        )
    tmp_path.replace(payload_path)
    return payload_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("store", "verify", "restore"),
        help="Archive action to perform for the configured SNAPSHOT_ID.",
    )
    parser.add_argument(
        "--env-file",
        default=str(REPO_ROOT / ".env"),
        help="Path to .env file providing RESEARCH_SNAPSHOT_ARCHIVE_* (default: repo-root .env).",
    )
    args = parser.parse_args()

    load_dotenv_keys(Path(args.env_file), set(ARCHIVE_ENV_VARS))
    archive_dir = resolve_archive_dir(_require_archive_env("RESEARCH_SNAPSHOT_ARCHIVE_DIR"))
    raw_key = _require_archive_env("RESEARCH_SNAPSHOT_ARCHIVE_KEY")

    snapshot_dir = REPO_ROOT / "data" / "raw" / SNAPSHOT_ID
    manifest_path = snapshot_dir / "manifest.yaml"
    payload_path = snapshot_dir / "payload" / "property_listings_bangalore_residential_sale.csv"

    if args.command == "store":
        enc_path = store_raw_snapshot(SNAPSHOT_ID, manifest_path, payload_path, archive_dir, raw_key)
        print(f"Encrypted archive verified for '{SNAPSHOT_ID}' at '{enc_path}'.")
    elif args.command == "verify":
        sha = verify_raw_archive(SNAPSHOT_ID, manifest_path, archive_dir, raw_key)
        print(f"Encrypted archive for '{SNAPSHOT_ID}' decrypted and matched sha256 {sha}.")
    elif args.command == "restore":
        out_path = restore_raw_snapshot(SNAPSHOT_ID, manifest_path, payload_path, archive_dir, raw_key)
        print(f"Restored '{SNAPSHOT_ID}' payload from encrypted archive to {out_path.relative_to(REPO_ROOT)}.")


if __name__ == "__main__":
    main()
