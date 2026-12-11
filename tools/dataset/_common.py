"""Shared helpers for tools/dataset/ scripts.

No production-DB-connecting code belongs here — this module is imported
by export_snapshot.py (production access), prepare_dataset.py (no
production access, ever), and archive_snapshot.py (no production access, ever).
"""
import hashlib
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# The raw snapshot id this whole issue-#2 pipeline currently targets.
# Snapshots are immutable once taken (see data/raw/README.md and
# research/experiment-conventions.md: "never reuse a dataset version for
# a different snapshot"). To take a new extraction, bump this to a new
# dated/versioned id (e.g. ps-dataset-20261015-v002) instead of
# overwriting this one.
SNAPSHOT_ID = "ps-dataset-20260930-v001"


def get_git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
    except Exception:
        return "unknown"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def read_manifest_checksum(manifest_path: Path) -> str:
    """Extract the recorded payload sha256 from a hand-rolled manifest.yaml.

    Each manifest has exactly one `sha256: <hex>` line under `payload:`.
    Not a general YAML parser — good enough for this repo's own generated
    manifest shape, and avoids adding a YAML dependency for one field.
    """
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("sha256:"):
            return stripped.split("sha256:", 1)[1].strip()
    raise ValueError(f"No 'sha256:' line found in {manifest_path}")


def load_dotenv_keys(env_file: Path, allowed_keys: set[str]) -> None:
    """Load only `allowed_keys` from a `.env` file without overwriting os.environ."""
    if not env_file.exists():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key not in allowed_keys or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ[key] = value


def ensure_private_dir(dir_path: Path) -> None:
    """Create a directory if needed and restrict it to owner-only (0700) on POSIX."""
    dir_path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(dir_path, 0o700)


def write_private_bytes(path: Path, data: bytes) -> None:
    """Write bytes to `path` with owner-only (0600) permissions on POSIX."""
    ensure_private_dir(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    if os.name == "posix":
        os.chmod(path, 0o600)


def enforce_private_file(path: Path) -> None:
    """Restrict an existing file to owner-only (0600) permissions on POSIX."""
    if os.name == "posix":
        os.chmod(path, 0o600)


def is_finalised_in_git(manifest_path: Path) -> bool:
    """Return True if `manifest_path` is already committed in Git HEAD."""
    try:
        rel_path = manifest_path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return False
    res = subprocess.run(
        ["git", "cat-file", "-e", f"HEAD:{rel_path}"],
        cwd=REPO_ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return res.returncode == 0


def snapshot_action(manifest_path: Path, payload_path: Path) -> str:
    """Decide what an export/prepare script should do given existing state.

    Snapshots are immutable once finalised (see data/raw/README.md and
    research/experiment-conventions.md: "never reuse a dataset version
    for a different snapshot"), while a committed manifest with no local
    payload (e.g. a fresh clone) must still be reproducible. Returns one of:

    - "create"    — no manifest exists on disk or in Git HEAD: do a fresh
                     extraction/build and write both payload and manifest.
    - "verify"    — manifest and payload both exist: checksum-verify the
                     existing payload against the manifest, never rewrite
                     either file.
    - "reproduce" — manifest exists on disk but payload is missing:
                     regenerate/restore the payload to a temporary path,
                     compare its checksum against the committed manifest,
                     and only install it if the checksum matches exactly.
    """
    if manifest_path.exists():
        return "verify" if payload_path.exists() else "reproduce"
    if is_finalised_in_git(manifest_path):
        raise RuntimeError(
            f"Refusing to recreate or overwrite finalised snapshot manifest {manifest_path}; "
            "bump SNAPSHOT_ID to a new version instead."
        )
    return "create"
