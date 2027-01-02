"""Automatic Steam account linking (OpenID 2.0) and owned game library sync.

Supports:
1. Official Steam OpenID 2.0 browser sign-in (returns verified 17-digit SteamID64).
2. Optional Steam Web API key sync (`IPlayerService/GetOwnedGames/v1` + `GetPlayerSummaries/v2`).
3. Zero-API-key sync via Steam public XML games feed (`/games?tab=all&xml=1`).
4. Zero-API-key fallback via local Steam client (`userdata/<account_id>/config/localconfig.vdf`
   + `steamapps/appmanifest_*.acf`) resolved in batch via Valve's unauthenticated
   `IStoreBrowseService/GetItems/v1/` API (works even when Valve redirects `/games` to login).
"""

from __future__ import annotations

import json
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from pydantic import BaseModel, Field

STEAM_OPENID_ENDPOINT = "https://steamcommunity.com/openid/login"
STEAM_API_BASE = "https://api.steampowered.com"
STEAMID64_BASE = 76561197960265728
_STEAM_ID64_RE = re.compile(r"^\d{17}$")
_CLAIMED_ID_RE = re.compile(r"^https?://steamcommunity\.com/openid/id/(\d{17})/?$")
_APP_BLOCK_RE = re.compile(r'"(\d{2,8})"\s*\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}')
_PLAYTIME_RE = re.compile(r'"Playtime"\s*"(\d+)"')
_LAST_PLAYED_RE = re.compile(r'"LastPlayed"\s*"(\d+)"')
_APPMANIFEST_RE = re.compile(r"^appmanifest_(\d+)\.acf$")
_SIZE_ON_DISK_RE = re.compile(r'"SizeOnDisk"\s*"(\d+)"')
_STORAGE_REQ_RE = re.compile(
    r"(?:Storage|Hard\s+Drive|Hard\s+Disk(?:\s+Space)?|Disk\s+Space)\s*:?\s*(?:At\s+least\s+)?(\d+(?:[.,]\d+)?)\s*(TB|GB|MB)",
    re.IGNORECASE,
)


class _GamesFeedLoginRequired(Exception):
    """Raised when Valve redirects unauthenticated `/games` requests to `/login/`."""


class OwnedSteamGame(BaseModel):
    app_id: int
    title: str
    playtime_hours: float = 0.0
    estimated_install_gb: int | None = None
    icon_url: str | None = None


class SteamSyncResult(BaseModel):
    steam_id: str
    persona_name: str
    profile_url: str
    games: list[OwnedSteamGame] = Field(default_factory=list)
    source: str = "xml"


def default_local_steam_dirs() -> list[Path]:
    """Return standard Steam installation directories across macOS, Windows, and Linux."""
    home = Path.home()
    candidates: list[Path] = [
        home / "Library" / "Application Support" / "Steam",
        home / ".local" / "share" / "Steam",
        home / ".steam" / "steam",
    ]
    prog_x86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    prog = os.environ.get("ProgramFiles") or r"C:\Program Files"
    candidates.extend([Path(prog_x86) / "Steam", Path(prog) / "Steam"])
    return candidates


def parse_steam_identifier(raw: str) -> tuple[str, str]:
    """Parse a SteamID64, Steam profile URL, or vanity URL name.

    Returns `("steamid", "7656...")` or `("vanity", "username")`.
    """
    value = (raw or "").strip()
    if not value:
        raise ValueError("Steam profil adresi, kullanıcı adı veya SteamID64 girin.")

    if _STEAM_ID64_RE.match(value):
        return "steamid", value

    candidate_url = value if "://" in value else (f"https://{value}" if "steamcommunity.com/" in value else "")
    if candidate_url:
        parsed = urlparse(candidate_url)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0].lower() == "profiles" and _STEAM_ID64_RE.match(parts[1]):
            return "steamid", parts[1]
        if len(parts) >= 2 and parts[0].lower() == "id":
            return "vanity", parts[1]

    if re.match(r"^[A-Za-z0-9._-]+$", value):
        return "vanity", value

    raise ValueError(
        "Geçersiz Steam profil bilgisi. Örnek: https://steamcommunity.com/id/kullanici veya 17 haneli SteamID64."
    )


def build_steam_openid_url(return_to: str, realm: str) -> str:
    """Build official Steam OpenID 2.0 login redirect URL."""
    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": return_to,
        "openid.realm": realm,
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return f"{STEAM_OPENID_ENDPOINT}?{urlencode(params)}"


def verify_steam_openid_callback(
    params: dict[str, str],
    *,
    http_client: httpx.Client | None = None,
) -> str:
    """Verify a Steam OpenID 2.0 callback response and return the verified SteamID64."""
    claimed_id = str(params.get("openid.claimed_id") or "").strip()
    match = _CLAIMED_ID_RE.match(claimed_id)
    if not match:
        raise ValueError("Steam OpenID yanıtında geçerli bir SteamID64 bulunamadı.")

    verify_payload = dict(params)
    verify_payload["openid.mode"] = "check_authentication"

    client = http_client or httpx.Client(timeout=15.0)
    owns_client = http_client is None
    try:
        resp = client.post(STEAM_OPENID_ENDPOINT, data=verify_payload)
        resp.raise_for_status()
        body = resp.text or ""
    except httpx.HTTPError as exc:
        raise ValueError(f"Steam OpenID doğrulaması yapılamadı: {exc}") from exc
    finally:
        if owns_client:
            client.close()

    if "is_valid:true" not in body.lower():
        raise ValueError("Steam OpenID doğrulaması reddedildi (is_valid != true).")

    return match.group(1)


def _private_profile_error() -> ValueError:
    return ValueError(
        "Steam oyun listeniz gizli görünüyor. Steam'de Profil -> Profili Düzenle -> Gizlilik Ayarları -> "
        "'Oyun Detayları' ayarını 'Herkese Açık' yapıp tekrar deneyin veya isteğe bağlı bir Steam Web API Anahtarı girin."
    )


def _login_required_error() -> ValueError:
    return ValueError(
        "Valve, giriş yapılmamış Steam oyun listesi sayfasını kısıtladığı için yerel Steam kurulumu bulunamadığında "
        "ücretsiz bir Steam Web API Anahtarı gerekir. steamcommunity.com/dev/apikey adresinden 10 saniyede alıp "
        "aşağıya yapıştırabilirsiniz."
    )


def _fetch_public_profile_info(
    client: httpx.Client,
    kind: str,
    ident: str,
) -> tuple[str, str, str, bool]:
    """Fetch public profile XML (`/?xml=1`) returning `(steam_id64, persona_name, profile_url, is_public)`."""
    segment = f"profiles/{ident}" if kind == "steamid" else f"id/{ident}"
    default_id = ident if kind == "steamid" else ""
    default_url = f"https://steamcommunity.com/{segment}"
    try:
        resp = client.get(f"{default_url}/?xml=1", follow_redirects=True)
        if resp.status_code != 200:
            return default_id, default_id or ident, default_url, False
        text = resp.text or ""
        if "<profile" not in text:
            return default_id, default_id or ident, default_url, False
        root = ET.fromstring(text)
    except (httpx.HTTPError, ET.ParseError):
        return default_id, default_id or ident, default_url, False

    sid = (root.findtext("steamID64") or "").strip() or default_id
    persona = (root.findtext("steamID") or "").strip() or sid or ident
    custom_url = (root.findtext("customURL") or "").strip()
    privacy = (root.findtext("privacyState") or "").strip().lower()
    profile_url = (
        f"https://steamcommunity.com/id/{custom_url}"
        if custom_url
        else (f"https://steamcommunity.com/profiles/{sid}" if sid else default_url)
    )
    return sid, persona, profile_url, (privacy == "public")


def parse_storage_gb_from_requirements(
    pc_requirements: Any,
    linux_requirements: Any = None,
) -> int | None:
    """Extract required disk space in GB (rounded up) from Steam Store requirements."""
    found_gb: list[int] = []
    for req_block in (pc_requirements, linux_requirements):
        if not isinstance(req_block, dict):
            continue
        raw = f"{req_block.get('minimum') or ''} {req_block.get('recommended') or ''}"
        plain = re.sub(r"<[^>]+>", " ", raw)
        for num_str, unit in _STORAGE_REQ_RE.findall(plain):
            try:
                val = float(num_str.replace(",", "."))
            except ValueError:
                continue
            u = unit.upper()
            if u == "TB":
                gb = int(math.ceil(val * 1024.0))
            elif u == "GB":
                gb = int(math.ceil(val))
            else:
                gb = int(math.ceil(val / 1024.0))
            if gb > 0:
                found_gb.append(max(1, gb))
    return max(found_gb) if found_gb else None


def fetch_steam_storage_gb(
    app_id: int,
    *,
    http_client: httpx.Client | None = None,
) -> int | None:
    """Fetch official storage requirement in GB for a Steam AppID from Steam Store appdetails."""
    aid = int(app_id)
    if aid <= 0:
        return None
    client = http_client or httpx.Client(
        timeout=12.0,
        headers={"User-Agent": "runpod-now/1.0 (+https://github.com/mertcanureten/runpod_now)"},
    )
    owns_client = http_client is None
    try:
        resp = client.get(
            "https://store.steampowered.com/api/appdetails",
            params={"appids": str(aid), "l": "english"},
        )
        if resp.status_code != 200:
            return None
        entry = (resp.json() or {}).get(str(aid)) or {}
        if not entry.get("success"):
            return None
        data = entry.get("data") or {}
        return parse_storage_gb_from_requirements(
            data.get("pc_requirements"),
            data.get("linux_requirements"),
        )
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if owns_client:
            client.close()


def read_local_installed_sizes_gb(steam_dirs: list[Path] | None = None) -> dict[int, int]:
    """Read exact `SizeOnDisk` in GB for locally installed Steam games from `appmanifest_*.acf`."""
    roots = default_local_steam_dirs() if steam_dirs is None else steam_dirs
    sizes: dict[int, int] = {}
    for root in roots:
        steamapps_dir = root / "steamapps"
        try:
            if not steamapps_dir.is_dir():
                continue
            for entry in steamapps_dir.iterdir():
                m = _APPMANIFEST_RE.match(entry.name)
                if not m:
                    continue
                aid = int(m.group(1))
                text = entry.read_text(encoding="utf-8", errors="ignore")
                sm = _SIZE_ON_DISK_RE.search(text)
                if sm:
                    raw_bytes = int(sm.group(1))
                    if raw_bytes > 0:
                        sizes[aid] = max(1, int(math.ceil(raw_bytes / (1024 ** 3))))
        except OSError:
            continue
    return sizes


def read_local_steam_apps(
    steam_id64: str,
    *,
    steam_dirs: list[Path] | None = None,
) -> list[tuple[int, float]]:
    """Read `(app_id, playtime_hours)` pairs from the local Steam client's `localconfig.vdf` & manifests."""
    roots = default_local_steam_dirs() if steam_dirs is None else steam_dirs
    target_account_id = ""
    if _STEAM_ID64_RE.match((steam_id64 or "").strip()):
        target_account_id = str(int(steam_id64.strip()) - STEAMID64_BASE)

    playtimes: dict[int, float] = {}

    for root in roots:
        try:
            if not root.exists():
                continue
        except OSError:
            continue

        # 1. Parse localconfig.vdf for matching Steam account (or single local account)
        userdata_dir = root / "userdata"
        lc_candidates: list[Path] = []
        try:
            if userdata_dir.is_dir():
                if target_account_id and (userdata_dir / target_account_id / "config" / "localconfig.vdf").is_file():
                    lc_candidates.append(userdata_dir / target_account_id / "config" / "localconfig.vdf")
                else:
                    numeric_dirs = [p for p in userdata_dir.iterdir() if p.is_dir() and p.name.isdigit()]
                    if len(numeric_dirs) == 1:
                        lc = numeric_dirs[0] / "config" / "localconfig.vdf"
                        if lc.is_file():
                            lc_candidates.append(lc)
        except OSError:
            pass

        for lc_path in lc_candidates:
            try:
                raw = lc_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            apps_pos = raw.find('"apps"')
            chunk = raw[apps_pos:] if apps_pos != -1 else raw
            for raw_aid, body in _APP_BLOCK_RE.findall(chunk):
                aid = int(raw_aid)
                if aid <= 0:
                    continue
                pt_m = _PLAYTIME_RE.search(body)
                lp_m = _LAST_PLAYED_RE.search(body)
                if not pt_m and not lp_m:
                    continue
                hours = round(int(pt_m.group(1)) / 60.0, 1) if pt_m else 0.0
                if aid not in playtimes or hours > playtimes[aid]:
                    playtimes[aid] = hours

        # 2. Merge any locally installed appmanifest_*.acf files
        steamapps_dir = root / "steamapps"
        try:
            if steamapps_dir.is_dir():
                for entry in steamapps_dir.iterdir():
                    m = _APPMANIFEST_RE.match(entry.name)
                    if m:
                        aid = int(m.group(1))
                        if aid > 0 and aid not in playtimes:
                            playtimes[aid] = 0.0
        except OSError:
            pass

    items = sorted(playtimes.items(), key=lambda kv: (-kv[1], kv[0]))
    return items


def _resolve_app_titles_via_store(
    client: httpx.Client,
    app_entries: list[tuple[int, float]],
) -> list[OwnedSteamGame]:
    """Resolve AppIDs into real game titles via Valve's unauthenticated `IStoreBrowseService/GetItems/v1/`."""
    if not app_entries:
        return []
    hours_by_id = dict(app_entries)
    resolved: list[OwnedSteamGame] = []
    seen: set[int] = set()
    chunk_size = 40

    for offset in range(0, len(app_entries), chunk_size):
        chunk = app_entries[offset : offset + chunk_size]
        req_json = json.dumps(
            {
                "ids": [{"appid": aid} for aid, _ in chunk],
                "context": {"language": "english", "country_code": "US"},
            }
        )
        try:
            resp = client.get(
                f"{STEAM_API_BASE}/IStoreBrowseService/GetItems/v1/",
                params={"input_json": req_json},
            )
            if resp.status_code != 200:
                continue
            items = ((resp.json() or {}).get("response") or {}).get("store_items") or []
        except (httpx.HTTPError, ValueError):
            continue

        for item in items:
            if not isinstance(item, dict) or item.get("success") != 1:
                continue
            raw_type = item.get("type")
            # type == 0 is a game (skip tools/videos/DLCs/hardware)
            if raw_type not in (0, None):
                continue
            app_id = int(item.get("appid") or item.get("id") or 0)
            name = str(item.get("name") or "").strip()
            if app_id <= 0 or not name or app_id in seen:
                continue
            seen.add(app_id)
            resolved.append(
                OwnedSteamGame(
                    app_id=app_id,
                    title=name,
                    playtime_hours=hours_by_id.get(app_id, 0.0),
                    icon_url=(
                        f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
                    ),
                )
            )

    resolved.sort(key=lambda g: (-g.playtime_hours, g.title.lower()))
    return resolved


def _fetch_via_web_api(
    client: httpx.Client,
    kind: str,
    ident: str,
    api_key: str,
) -> SteamSyncResult:
    steam_id = ident
    if kind == "vanity":
        res = client.get(
            f"{STEAM_API_BASE}/ISteamUser/ResolveVanityURL/v1/",
            params={"key": api_key, "vanityurl": ident},
        )
        res.raise_for_status()
        payload = (res.json() or {}).get("response") or {}
        if payload.get("success") != 1 or not payload.get("steamid"):
            raise ValueError(f"Steam kullanıcı adı çözümlenemedi: {ident}")
        steam_id = str(payload["steamid"])

    owned_resp = client.get(
        f"{STEAM_API_BASE}/IPlayerService/GetOwnedGames/v1/",
        params={
            "key": api_key,
            "steamid": steam_id,
            "include_appinfo": 1,
            "include_played_free_games": 1,
            "format": "json",
        },
    )
    owned_resp.raise_for_status()
    raw_games = ((owned_resp.json() or {}).get("response") or {}).get("games") or []
    if not raw_games:
        raise _private_profile_error()

    persona_name = steam_id
    profile_url = f"https://steamcommunity.com/profiles/{steam_id}"
    try:
        sum_resp = client.get(
            f"{STEAM_API_BASE}/ISteamUser/GetPlayerSummaries/v2/",
            params={"key": api_key, "steamids": steam_id},
        )
        if sum_resp.status_code == 200:
            players = ((sum_resp.json() or {}).get("response") or {}).get("players") or []
            if players:
                persona_name = str(players[0].get("personaname") or steam_id)
                profile_url = str(players[0].get("profileurl") or profile_url)
    except httpx.HTTPError:
        pass

    games: list[OwnedSteamGame] = []
    for item in raw_games:
        app_id = int(item.get("appid") or 0)
        name = str(item.get("name") or "").strip()
        if app_id <= 0 or not name:
            continue
        minutes = float(item.get("playtime_forever") or 0.0)
        games.append(
            OwnedSteamGame(
                app_id=app_id,
                title=name,
                playtime_hours=round(minutes / 60.0, 1),
                icon_url=(
                    f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
                ),
            )
        )
    games.sort(key=lambda g: (-g.playtime_hours, g.title.lower()))
    return SteamSyncResult(
        steam_id=steam_id,
        persona_name=persona_name,
        profile_url=profile_url,
        games=games,
        source="web_api",
    )


def _fetch_via_xml_feed(
    client: httpx.Client,
    kind: str,
    ident: str,
) -> SteamSyncResult:
    segment = f"profiles/{ident}" if kind == "steamid" else f"id/{ident}"
    url = f"https://steamcommunity.com/{segment}/games?tab=all&xml=1"
    resp = client.get(url, follow_redirects=True)
    resp.raise_for_status()
    if "/login" in str(resp.url).lower():
        raise _GamesFeedLoginRequired()
    text = resp.text or ""
    if not text.lstrip().startswith("<?xml") and "<gamesList" not in text:
        low_text = text.lower()
        if "sign in" in low_text or "steamcommunity.com/login" in low_text:
            raise _GamesFeedLoginRequired()
        raise _private_profile_error()

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise _private_profile_error() from exc

    err_el = root.find("error")
    if err_el is not None and (err_el.text or "").strip():
        err_text = (err_el.text or "").strip()
        if "private" in err_text.lower() or "could not be found" not in err_text.lower():
            raise _private_profile_error()
        raise ValueError(f"Steam profili bulunamadı: {err_text}")

    steam_id = (root.findtext("steamID64") or "").strip() or (ident if kind == "steamid" else "")
    persona_name = (root.findtext("steamID") or "").strip() or steam_id or ident
    profile_url = (
        f"https://steamcommunity.com/profiles/{steam_id}"
        if steam_id
        else f"https://steamcommunity.com/{segment}"
    )

    games: list[OwnedSteamGame] = []
    games_node = root.find("games")
    if games_node is not None:
        for game_el in games_node.findall("game"):
            raw_id = (game_el.findtext("appID") or "").strip()
            name = (game_el.findtext("name") or "").strip()
            if not raw_id.isdigit() or not name:
                continue
            app_id = int(raw_id)
            raw_hours = (game_el.findtext("hoursOnRecord") or "0").replace(",", "").strip()
            try:
                hours = float(raw_hours)
            except ValueError:
                hours = 0.0
            games.append(
                OwnedSteamGame(
                    app_id=app_id,
                    title=name,
                    playtime_hours=round(hours, 1),
                    icon_url=(
                        f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
                    ),
                )
            )

    if not games:
        raise _private_profile_error()

    games.sort(key=lambda g: (-g.playtime_hours, g.title.lower()))
    return SteamSyncResult(
        steam_id=steam_id,
        persona_name=persona_name,
        profile_url=profile_url,
        games=games,
        source="xml",
    )


def fetch_steam_owned_games(
    identifier: str,
    *,
    api_key: str = "",
    http_client: httpx.Client | None = None,
    local_steam_dirs: list[Path] | None = None,
) -> SteamSyncResult:
    """Fetch owned Steam games via Web API, public XML feed, or local Steam client + Store Browse API."""
    kind, ident = parse_steam_identifier(identifier)
    client = http_client or httpx.Client(
        timeout=20.0,
        headers={"User-Agent": "runpod-now/1.0 (+https://github.com/mertcanureten/runpod_now)"},
    )
    owns_client = http_client is None
    try:
        clean_key = (api_key or "").strip()
        if clean_key:
            return _fetch_via_web_api(client, kind, ident, clean_key)

        steam_id64, persona_name, profile_url, _is_public = _fetch_public_profile_info(client, kind, ident)
        try:
            return _fetch_via_xml_feed(client, kind, ident)
        except _GamesFeedLoginRequired:
            pass

        if steam_id64:
            local_entries = read_local_steam_apps(steam_id64, steam_dirs=local_steam_dirs)
            if local_entries:
                resolved = _resolve_app_titles_via_store(client, local_entries)
                if resolved:
                    local_sizes = read_local_installed_sizes_gb(local_steam_dirs)
                    if local_sizes:
                        for game in resolved:
                            if game.app_id in local_sizes:
                                game.estimated_install_gb = local_sizes[game.app_id]
                    return SteamSyncResult(
                        steam_id=steam_id64,
                        persona_name=persona_name or steam_id64,
                        profile_url=profile_url or f"https://steamcommunity.com/profiles/{steam_id64}",
                        games=resolved,
                        source="local_steam",
                    )

        raise _login_required_error()
    except ValueError:
        raise
    except httpx.HTTPError as exc:
        raise ValueError(f"Steam kütüphanesine erişilemedi: {exc}") from exc
    finally:
        if owns_client:
            client.close()
