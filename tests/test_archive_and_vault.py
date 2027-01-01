"""Tests for deterministic tar.gz archives, zip-slip protection, and local SaveVault."""

from __future__ import annotations

import tarfile
from pathlib import Path

import pytest

from runpod_now.sync.archive import create_tar_gz, safe_extract_tar_gz, verify_sha256
from runpod_now.sync.vault import SaveVault


def test_archive_pack_verify_and_extract(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "slot1").mkdir(parents=True)
    (src / "slot1" / "save.dat").write_bytes(b"level=42;hp=100")
    (src / "settings.ini").write_text("fullscreen=1\n", encoding="utf-8")

    archive = tmp_path / "out.tar.gz"
    sha, size, count = create_tar_gz(src, archive)
    assert count == 2
    assert size > 0
    assert verify_sha256(archive, sha)
    assert not verify_sha256(archive, "0" * 64)

    dst = tmp_path / "extracted"
    safe_extract_tar_gz(archive, dst)
    assert (dst / "slot1" / "save.dat").read_bytes() == b"level=42;hp=100"
    assert (dst / "settings.ini").read_text(encoding="utf-8") == "fullscreen=1\n"


def test_safe_extract_blocks_path_traversal(tmp_path: Path) -> None:
    malicious_tar = tmp_path / "evil.tar.gz"
    payload_file = tmp_path / "p.txt"
    payload_file.write_text("evil", encoding="utf-8")

    with tarfile.open(malicious_tar, "w:gz") as tf:
        tf.add(payload_file, arcname="../../escape.txt")

    with pytest.raises(ValueError, match="Unsafe archive path"):
        safe_extract_tar_gz(malicious_tar, tmp_path / "dest")


def test_vault_commit_rollback_and_pruning(tmp_path: Path) -> None:
    vault = SaveVault(tmp_path / "vault", max_snapshots=2)
    assert vault.get_latest() is None

    snapshots: list[str] = []
    for i in range(4):
        src = tmp_path / f"run_{i}"
        src.mkdir()
        (src / "progress.txt").write_text(f"chapter={i}", encoding="utf-8")
        arc = tmp_path / f"arc_{i}.tar.gz"
        sha, _, count = create_tar_gz(src, arc)

        manifest, _ = vault.commit_snapshot(
            arc,
            expected_sha256=sha,
            file_count=count,
            source_pod_id=f"pod_{i}",
            steam_cloud_synced=True,
            ludusavi_games=["Elden Ring"],
            snapshot_id=f"20260101T00000{i}Z",
        )
        snapshots.append(manifest.snapshot_id)

    # Only max_snapshots=2 should remain
    remaining = vault.list_snapshots()
    assert len(remaining) == 2
    assert remaining[0].snapshot_id == snapshots[-1]

    # Rollback to older surviving snapshot
    older_id = remaining[1].snapshot_id
    rolled = vault.rollback_to(older_id)
    assert rolled.snapshot_id == older_id
    latest = vault.get_latest()
    assert latest is not None
    assert latest[0].snapshot_id == older_id


def test_vault_rejects_corrupted_sha256(tmp_path: Path) -> None:
    vault = SaveVault(tmp_path / "vault")
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.bin").write_bytes(b"abc")
    arc = tmp_path / "a.tar.gz"
    create_tar_gz(src, arc)

    with pytest.raises(ValueError, match="integrity check failed"):
        vault.commit_snapshot(arc, expected_sha256="deadbeef", file_count=1)
