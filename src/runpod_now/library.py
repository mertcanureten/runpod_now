"""Local Cloud Game Library store for GeForce NOW-style quick launch and save matching."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from runpod_now.config import default_data_dir
from runpod_now.models import SyncManifest

# Popular titles whose anti-cheat rejects Linux/Proton ("Denied", plus the Hyperion- and RICOCHET-style
# "Broken" ones). Source: github.com/AreWeAntiCheatYet/AreWeAntiCheatYet (MIT), January 2027.
ANTICHEAT_BLOCKED_APP_IDS = frozenset({
    252490, 271590, 359550, 578080, 736220, 760160, 1085660, 1172470, 1238810, 1238840, 1262240, 1517290,
    1811260, 1849250, 1922010, 1928420, 1938090, 2073620, 2140330, 2488620, 2641470, 2669320, 2705130,
    2807960, 3065800, 3230400, 3606480,
})
ANTICHEAT_WARNING = (
    "Bu oyunun hile koruması Linux sunucularını reddediyor. Oyun hiç açılmayabilir veya yalnızca "
    "çevrimdışı modu çalışabilir; sunucu ücreti yine de işler."
)

DEMO_GAME_IDS = {"cyberpunk-2077", "elden-ring", "baldurs-gate-3", "witcher-3"}


class LibraryGame(BaseModel):
    """Represents a launchable game or environment tile in the user's library."""

    game_id: str
    title: str
    steam_app_id: int | None = None
    moonlight_app: str = "Steam"
    genre: str = "Steam Proton"
    estimated_install_gb: int | None = None
    size_checked: bool = False
    playtime_hours: float = 0.0
    source: str = "manual"
    pinned: bool = False
    notes: str = ""
    accent_seed: int = 1
    last_played_at: datetime | None = None


class LibraryDocument(BaseModel):
    games: list[LibraryGame] = Field(default_factory=list)


DEFAULT_LIBRARY_GAMES: list[dict[str, object]] = [
    {
        "game_id": "steam-big-picture",
        "title": "Steam Big Picture",
        "steam_app_id": None,
        "moonlight_app": "Steam",
        "genre": "Tam Ekran Konsol Arayüzü",
        "estimated_install_gb": 2,
        "source": "system",
        "pinned": True,
        "notes": "Tam ekran Steam kütüphanesi",
        "accent_seed": 1,
    },
    {
        "game_id": "cyberpunk-2077",
        "title": "Cyberpunk 2077",
        "steam_app_id": 1091500,
        "moonlight_app": "Steam",
        "genre": "Aksiyon RPG · Proton Gold",
        "estimated_install_gb": 70,
        "pinned": True,
        "notes": "NVENC 1080p/1440p yüksek bitrate önerilir",
        "accent_seed": 2,
    },
    {
        "game_id": "elden-ring",
        "title": "Elden Ring",
        "steam_app_id": 1245620,
        "moonlight_app": "Steam",
        "genre": "Aksiyon RPG · Proton Platinum",
        "estimated_install_gb": 60,
        "pinned": True,
        "notes": "Ludusavi + Steam Cloud çift kayıt korumalı",
        "accent_seed": 3,
    },
    {
        "game_id": "baldurs-gate-3",
        "title": "Baldur's Gate 3",
        "steam_app_id": 1086940,
        "moonlight_app": "Steam",
        "genre": "CRPG · Proton Platinum",
        "estimated_install_gb": 115,
        "pinned": False,
        "notes": "120 GB+ geçici disk alanı kullanır",
        "accent_seed": 4,
    },
    {
        "game_id": "witcher-3",
        "title": "The Witcher 3: Wild Hunt",
        "steam_app_id": 292030,
        "moonlight_app": "Steam",
        "genre": "Açık Dünya RPG · Proton Platinum",
        "estimated_install_gb": 55,
        "pinned": False,
        "notes": "Steam Cloud ve yerel save senkronlu",
        "accent_seed": 5,
    },
    {
        "game_id": "remote-desktop",
        "title": "Uzak Masaüstü (X11)",
        "steam_app_id": None,
        "moonlight_app": "Desktop",
        "genre": "Sistem & Lutris Kurulumu",
        "estimated_install_gb": 1,
        "source": "system",
        "pinned": False,
        "notes": "Steam dışı başlatıcılar ve dosya yönetimi",
        "accent_seed": 6,
    },
]


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug or f"game-{uuid.uuid4().hex[:8]}"


class GameLibraryStore:
    """Persists the user's cloud gaming shelf and matches games to local save snapshots."""

    def __init__(self, library_file: Path | None = None) -> None:
        self.library_file = library_file or (default_data_dir() / "library.json")

    def load(self) -> LibraryDocument:
        if not self.library_file.exists():
            doc = LibraryDocument(games=[LibraryGame.model_validate(item) for item in DEFAULT_LIBRARY_GAMES])
            self.save(doc)
            return doc
        raw = json.loads(self.library_file.read_text(encoding="utf-8"))
        return LibraryDocument.model_validate(raw)

    def save(self, doc: LibraryDocument) -> None:
        self.library_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.library_file.with_suffix(".json.tmp")
        tmp.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self.library_file)

    def list_enriched(
        self,
        snapshots: list[SyncManifest],
        ephemeral_volume_gb: int,
    ) -> list[dict[str, object]]:
        doc = self.load()
        existing_titles = {g.title.lower() for g in doc.games}

        # Auto-surface any games backed up by Ludusavi that aren't in library yet
        added_auto = False
        for snap in snapshots:
            for game_name in snap.ludusavi_games:
                if game_name.lower() not in existing_titles:
                    doc.games.append(
                        LibraryGame(
                            game_id=_slugify(game_name),
                            title=game_name,
                            moonlight_app="Steam",
                            genre="Ludusavi Kaydından Algılandı",
                            estimated_install_gb=35,
                            pinned=True,
                        )
                    )
                    existing_titles.add(game_name.lower())
                    added_auto = True
        if added_auto:
            self.save(doc)

        # Build lookup from game title -> newest snapshot containing it
        save_lookup: dict[str, SyncManifest] = {}
        for snap in snapshots:
            for gname in snap.ludusavi_games:
                key = gname.lower()
                if key not in save_lookup:
                    save_lookup[key] = snap

        latest_any = snapshots[0] if snapshots else None

        ordered = sorted(
            doc.games,
            key=lambda g: (
                g.game_id != "steam-big-picture",
                not g.pinned,
                -(g.last_played_at.timestamp() if g.last_played_at else 0.0),
                -g.playtime_hours,
                g.title.lower(),
            ),
        )

        results: list[dict[str, object]] = []
        for g in ordered:
            matched_snap = save_lookup.get(g.title.lower())
            if matched_snap is None and g.game_id == "steam-big-picture" and latest_any is not None:
                matched_snap = latest_any

            cover_url = (
                f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{g.steam_app_id}/header.jpg"
                if g.steam_app_id
                else None
            )
            results.append(
                {
                    **g.model_dump(mode="json"),
                    "cover_url": cover_url,
                    "fits_ephemeral_disk": (
                        True
                        if g.estimated_install_gb is None
                        else (g.estimated_install_gb <= max(1, ephemeral_volume_gb - 8))
                    ),
                    "compat_warning": ANTICHEAT_WARNING if g.steam_app_id in ANTICHEAT_BLOCKED_APP_IDS else None,
                    "has_verified_save": matched_snap is not None,
                    "matched_snapshot_id": matched_snap.snapshot_id if matched_snap else None,
                    "matched_saved_at": matched_snap.created_at.isoformat() if matched_snap else None,
                }
            )
        return results

    def upsert_game(
        self,
        *,
        title: str,
        steam_app_id: int | None = None,
        moonlight_app: str = "Steam",
        genre: str = "Steam Proton",
        estimated_install_gb: int | None = None,
        pinned: bool = False,
        notes: str = "",
        game_id: str | None = None,
    ) -> LibraryGame:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Oyun adı boş olamaz.")
        doc = self.load()
        gid = (game_id or "").strip() or _slugify(clean_title)
        norm_gb = max(1, int(estimated_install_gb)) if estimated_install_gb not in (None, "", 0) else None

        for idx, existing in enumerate(doc.games):
            if existing.game_id == gid:
                updated = existing.model_copy(
                    update={
                        "title": clean_title,
                        "steam_app_id": steam_app_id,
                        "moonlight_app": moonlight_app or "Steam",
                        "genre": genre or "Steam Proton",
                        "estimated_install_gb": norm_gb,
                        "size_checked": norm_gb is not None,
                        "pinned": bool(pinned),
                        "notes": notes,
                    }
                )
                doc.games[idx] = updated
                self.save(doc)
                return updated

        created = LibraryGame(
            game_id=gid,
            title=clean_title,
            steam_app_id=steam_app_id,
            moonlight_app=moonlight_app or "Steam",
            genre=genre or "Steam Proton",
            estimated_install_gb=norm_gb,
            size_checked=norm_gb is not None,
            pinned=bool(pinned),
            notes=notes,
            accent_seed=(len(doc.games) % 6) + 1,
        )
        doc.games.insert(0, created)
        self.save(doc)
        return created

    def sync_steam_games(
        self,
        owned_games: list[dict[str, Any]],
        *,
        replace_demo_games: bool = True,
    ) -> int:
        """Import owned Steam games into the local library, keeping system and manual tiles."""
        doc = self.load()
        if replace_demo_games and owned_games:
            doc.games = [
                g for g in doc.games
                if g.source == "system" or g.game_id not in DEMO_GAME_IDS
            ]

        by_appid: dict[int, int] = {
            g.steam_app_id: idx
            for idx, g in enumerate(doc.games)
            if g.steam_app_id is not None
        }
        sorted_owned = sorted(
            owned_games,
            key=lambda item: (-float(item.get("playtime_hours") or 0.0), str(item.get("title") or "").lower()),
        )
        imported = 0
        for rank, item in enumerate(sorted_owned):
            app_id = int(item.get("app_id") or 0)
            title = str(item.get("title") or "").strip()
            if app_id <= 0 or not title:
                continue
            hours = round(float(item.get("playtime_hours") or 0.0), 1)
            raw_gb = item.get("estimated_install_gb")
            known_gb = max(1, int(raw_gb)) if raw_gb not in (None, "", 0) else None
            genre = f"Steam · {hours:.1f} saat" if hours > 0 else "Steam Kütüphanesi"
            imported += 1

            existing_idx = by_appid.get(app_id)
            if existing_idx is not None:
                existing = doc.games[existing_idx]
                is_legacy_placeholder = (
                    existing.source == "steam"
                    and not existing.size_checked
                    and existing.estimated_install_gb == 40
                )
                next_gb = known_gb if known_gb is not None else (None if is_legacy_placeholder else existing.estimated_install_gb)
                next_checked = (known_gb is not None) or (existing.size_checked and not is_legacy_placeholder)
                doc.games[existing_idx] = existing.model_copy(
                    update={
                        "title": title,
                        "playtime_hours": hours,
                        "estimated_install_gb": next_gb,
                        "size_checked": next_checked,
                        "genre": genre if existing.source == "steam" else existing.genre,
                        "source": "steam" if existing.source in ("manual", "steam") else existing.source,
                    }
                )
            else:
                new_game = LibraryGame(
                    game_id=f"steam-{app_id}",
                    title=title,
                    steam_app_id=app_id,
                    moonlight_app="Steam",
                    genre=genre,
                    estimated_install_gb=known_gb,
                    size_checked=(known_gb is not None),
                    playtime_hours=hours,
                    source="steam",
                    pinned=(rank < 3),
                    notes="Tıklandığında bulut sunucuda otomatik kurulup başlatılır",
                    accent_seed=(app_id % 6) + 1,
                )
                by_appid[app_id] = len(doc.games)
                doc.games.append(new_game)

        self.save(doc)
        return imported

    def pending_steam_size_app_ids(self) -> list[int]:
        """Return Steam AppIDs needing real install size lookup (including legacy 40 GB placeholders)."""
        doc = self.load()
        candidates = [
            g for g in doc.games
            if g.source == "steam"
            and g.steam_app_id is not None
            and (
                not g.size_checked
                or (g.estimated_install_gb == 40 and not g.size_checked)
            )
        ]
        candidates.sort(key=lambda g: (not g.pinned, -g.playtime_hours, g.title.lower()))
        return [int(g.steam_app_id) for g in candidates if g.steam_app_id is not None]

    def update_steam_sizes(self, sizes_by_appid: dict[int, int | None]) -> int:
        """Persist real Steam storage sizes and mark those entries as checked."""
        if not sizes_by_appid:
            return 0
        doc = self.load()
        changed = 0
        for idx, g in enumerate(doc.games):
            if g.steam_app_id is None or g.steam_app_id not in sizes_by_appid:
                continue
            gb = sizes_by_appid[g.steam_app_id]
            norm_gb = max(1, int(gb)) if gb is not None and int(gb) > 0 else None
            doc.games[idx] = g.model_copy(
                update={
                    "estimated_install_gb": norm_gb,
                    "size_checked": True,
                }
            )
            changed += 1
        if changed:
            self.save(doc)
        return changed

    def delete_game(self, game_id: str) -> bool:
        doc = self.load()
        before = len(doc.games)
        doc.games = [g for g in doc.games if g.game_id != game_id]
        if len(doc.games) == before:
            return False
        self.save(doc)
        return True

    def mark_played(self, game_id: str) -> LibraryGame | None:
        doc = self.load()
        for idx, g in enumerate(doc.games):
            if g.game_id == game_id:
                updated = g.model_copy(update={"last_played_at": datetime.now(timezone.utc)})
                doc.games[idx] = updated
                self.save(doc)
                return updated
        return None
