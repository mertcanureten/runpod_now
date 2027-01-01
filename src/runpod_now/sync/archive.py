"""Cross-platform archive helpers with SHA-256 verification and zip-slip protection."""

from __future__ import annotations

import hashlib
import os
import tarfile
from pathlib import Path


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file using streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: Path, expected_sha256: str) -> bool:
    """Return True iff the file's SHA-256 matches expected_sha256."""
    return sha256_file(path).lower() == expected_sha256.strip().lower()


def create_tar_gz(source_dir: Path, archive_path: Path) -> tuple[str, int, int]:
    """Deterministically pack source_dir into archive_path.

    Returns (sha256, size_bytes, file_count).
    """
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    file_count = 0
    files = sorted(p for p in source_dir.rglob("*") if p.is_file())
    with tarfile.open(archive_path, "w:gz") as tf:
        for fpath in files:
            arcname = fpath.relative_to(source_dir).as_posix()
            tf.add(fpath, arcname=arcname, recursive=False)
            file_count += 1
    return sha256_file(archive_path), archive_path.stat().st_size, file_count


def safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> int:
    """Safely extract tar.gz into dest_dir while rejecting path traversal or links."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    extracted = 0
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise ValueError(f"Refusing to extract link member: {member.name}")
            target = (dest_dir / member.name).resolve()
            if target != dest_resolved and not str(target).startswith(str(dest_resolved) + os.sep):
                raise ValueError(f"Unsafe archive path detected: {member.name}")
            extracted += 1
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest_dir, filter="data")
        else:
            tf.extractall(dest_dir)
    return extracted
