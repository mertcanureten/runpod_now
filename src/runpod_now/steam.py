"""Automatic Steam account linking (OpenID 2.0) and owned game library sync.

Supports:
1. Official Steam OpenID 2.0 browser sign-in (returns verified 17-digit SteamID64).
2. Zero-API-key sync via Steam's official public XML games feed (`/games?tab=all&xml=1`).
3. Optional Steam Web API key sync (`IPlayerService/GetOwnedGames/v1` + `GetPlayerSummaries/v2`).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, urlparse

import httpx
from pydantic import BaseModel, Field

STEAM_OPENID_ENDPOINT = "https://steamcommunity.com/openid/login"
STEAM_API_BASE = "https://api.steampowered.com"
_STEAM_ID64_RE = re.compile(r"^\d{17}$")
_CLAIMED_ID_RE = re.compile(r"^https?://steamcommunity\.com/openid/id/(\d{17})/?$")


class OwnedSteamGame(BaseModel):
    app_id: int
    title: str
    playtime_hours: float = 0.0
    icon_url: str | None = None


class SteamSyncResult(BaseModel):
    steam_id: str
    persona_name: str
    profile_url: str
    games: list[OwnedSteamGame] = Field(default_factory=list)
    source: str = "xml"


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
    text = resp.text or ""
    if not text.lstrip().startswith("<?xml") and "<gamesList" not in text:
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
) -> SteamSyncResult:
    """Fetch owned Steam games via Web API (when `api_key` is set) or public XML games feed."""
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
        return _fetch_via_xml_feed(client, kind, ident)
    except ValueError:
        raise
    except httpx.HTTPError as exc:
        raise ValueError(f"Steam kütüphanesine erişilemedi: {exc}") from exc
    finally:
        if owns_client:
            client.close()
