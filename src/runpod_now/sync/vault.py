"""Local Save Vault — cross-platform (macOS & Windows) versioned snapshot storage.

Avoids OS symlinks (which require elevated privileges on Windows) by storing a
plain JSON pointer (`latest.json`) alongside versioned snapshot directories.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from runpod_now.models import SyncManifest
from runpod_now.sync.archive import sha256_file


class SaveVault:
    """Manages versioned local game save snapshots with integrity checks."""

    def __init__(self, root_dir: Path, max_snapshots: int = 10) -> None:
        self.root_dir = root_dir
        self.snapshots_dir = root_dir / "snapshots"
        self.latest_pointer = root_dir / "latest.json"
        self.max_snapshots = max(1, max_snapshots)

    def ensure_initialized(self) -> None:
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)

    def _snapshot_dir(self, snapshot_id: str) -> Path:
        return self.snapshots_dir / snapshot_id

    def archive_path_for(self, snapshot_id: str) -> Path:
        return self._snapshot_dir(snapshot_id) / "snapshot.tar.gz"

    def manifest_path_for(self, snapshot_id: str) -> Path:
        return self._snapshot_dir(snapshot_id) / "manifest.json"

    def commit_snapshot(
        self,
        temp_archive: Path,
        *,
        expected_sha256: str,
        file_count: int,
        source_pod_id: str | None = None,
        steam_cloud_synced: bool = False,
        ludusavi_games: list[str] | None = None,
        note: str = "",
        snapshot_id: str | None = None,
    ) -> tuple[SyncManifest, Path]:
        """Verify SHA-256 of downloaded archive, store as versioned snapshot, and update latest pointer."""
        self.ensure_initialized()
        actual_sha = sha256_file(temp_archive)
        if actual_sha.lower() != expected_sha256.strip().lower():
            raise ValueError(
                f"Save archive integrity check failed! Expected {expected_sha256}, got {actual_sha}"
            )

        now = datetime.now(timezone.utc)
        snap_id = snapshot_id or now.strftime("%Y%m%dT%H%M%S_%fZ")
        snap_dir = self._snapshot_dir(snap_id)
        snap_dir.mkdir(parents=True, exist_ok=True)

        dest_archive = self.archive_path_for(snap_id)
        shutil.copy2(temp_archive, dest_archive)

        manifest = SyncManifest(
            snapshot_id=snap_id,
            created_at=now,
            sha256=actual_sha,
            size_bytes=dest_archive.stat().st_size,
            file_count=file_count,
            source_pod_id=source_pod_id,
            steam_cloud_synced=steam_cloud_synced,
            ludusavi_games=list(ludusavi_games or []),
            note=note,
        )
        self.manifest_path_for(snap_id).write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        self._write_latest_pointer(snap_id)
        self.prune_old_snapshots()
        return manifest, dest_archive

    def _write_latest_pointer(self, snapshot_id: str) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.latest_pointer.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"latest_snapshot_id": snapshot_id}, indent=2), encoding="utf-8")
        tmp.replace(self.latest_pointer)

    def list_snapshots(self) -> list[SyncManifest]:
        """Return all stored snapshots ordered newest-first."""
        if not self.snapshots_dir.exists():
            return []
        manifests: list[SyncManifest] = []
        for entry in self.snapshots_dir.iterdir():
            m_path = entry / "manifest.json"
            if entry.is_dir() and m_path.is_file():
                try:
                    manifests.append(SyncManifest.model_validate_json(m_path.read_text(encoding="utf-8")))
                except Exception:
                    continue
        manifests.sort(key=lambda m: m.created_at, reverse=True)
        return manifests

    def get_snapshot(self, snapshot_id: str) -> tuple[SyncManifest, Path] | None:
        m_path = self.manifest_path_for(snapshot_id)
        a_path = self.archive_path_for(snapshot_id)
        if not m_path.is_file() or not a_path.is_file():
            return None
        manifest = SyncManifest.model_validate_json(m_path.read_text(encoding="utf-8"))
        return manifest, a_path

    def get_latest(self) -> tuple[SyncManifest, Path] | None:
        """Return (manifest, archive_path) for the active latest snapshot, if any."""
        if self.latest_pointer.is_file():
            try:
                data = json.loads(self.latest_pointer.read_text(encoding="utf-8"))
                snap_id = data.get("latest_snapshot_id")
                if snap_id:
                    found = self.get_snapshot(snap_id)
                    if found is not None:
                        return found
            except Exception:
                pass
        snapshots = self.list_snapshots()
        if not snapshots:
            return None
        return self.get_snapshot(snapshots[0].snapshot_id)

    def rollback_to(self, snapshot_id: str) -> SyncManifest:
        """Point `latest` to an earlier verified snapshot so next session restores it."""
        found = self.get_snapshot(snapshot_id)
        if found is None:
            raise FileNotFoundError(f"Snapshot not found: {snapshot_id}")
        manifest, archive_path = found
        if sha256_file(archive_path).lower() != manifest.sha256.lower():
            raise ValueError(f"Snapshot {snapshot_id} failed local SHA-256 verification")
        self._write_latest_pointer(snapshot_id)
        return manifest

    def prune_old_snapshots(self) -> list[str]:
        """Keep the newest `max_snapshots` (plus whatever `latest` points to)."""
        snapshots = self.list_snapshots()
        if len(snapshots) <= self.max_snapshots:
            return []

        protected_id: str | None = None
        if self.latest_pointer.is_file():
            try:
                protected_id = json.loads(self.latest_pointer.read_text(encoding="utf-8")).get(
                    "latest_snapshot_id"
                )
            except Exception:
                protected_id = None

        removed: list[str] = []
        keep_ids = {s.snapshot_id for s in snapshots[: self.max_snapshots]}
        if protected_id:
            keep_ids.add(protected_id)

        for snap in snapshots:
            if snap.snapshot_id not in keep_ids:
                shutil.rmtree(self._snapshot_dir(snap.snapshot_id), ignore_errors=True)
                removed.append(snap.snapshot_id)
        return removed
