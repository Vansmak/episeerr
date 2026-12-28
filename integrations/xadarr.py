"""
Xadarr Integration for Episeerr
───────────────────────────────
Provides:   Settings sync, playback webhooks,
            and a web dashboard at /xadarr for Xadarr Android TV app.

Sync API (prefix: /api/integration/xadarr):
    GET  /status           ← Xadarr pings this to verify the server is reachable
    GET  /settings         ← Xadarr pulls its full settings blob on new-device setup
    PUT  /settings         ← Xadarr pushes its settings blob (profile sync, addons, etc.)
    GET  /settings/backup  ← Download settings blob as a JSON file
    POST /settings/backup  ← Restore settings blob from an uploaded JSON file
    POST /webhook          ← Xadarr posts playback events (start/pause/stop/progress)
    GET  /pending          ← Returns series currently in episeerr_select state

Addon manifest (root-level, for Xadarr addon manager):
    GET  /api/addon/xadarr-bridge/manifest.json

Dashboard API (also under /api/integration/xadarr):
    GET/DELETE /history              ← playback event log
    GET        /dashboard/player/state
    GET        /dashboard/player/events  ← SSE stream

Generic notifications (top-level /api, not nested under /api/integration/xadarr —
must match {sync_server}/api/notify/recent, which is what NotificationPollManager
on the TV app actually polls):
    POST /api/notify         ← generic notification push (title/message/type/source)
    GET  /api/notify/recent  ← polled by NotificationPollManager for on-device toasts

Dashboard UI (prefix: /xadarr):
    GET /         ← SPA index.html
    GET /static/* ← JS / CSS

Data files:
    data/xadarr_settings.json        ← settings blob synced from TV app
    data/xadarr_history.json         ← playback event log (last 500)

Outbound webhooks (fires to xadarr-server):
    episode.grabbed   — Sonarr grabbed an episode for download
    episode.ready     — Sonarr imported a downloaded episode
    rule.triggered    — Episeerr ran a rule (media_processor)
    rule.assigned     — User assigned a rule to a pending series
    watchlist.requested — Series added to pending/selection queue
"""

import os
import json
import queue
import logging
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from flask import Blueprint, jsonify, request, send_from_directory, Response, stream_with_context, redirect, render_template
from integrations.base import ServiceIntegration
from episeerr_utils import http as _http

logger = logging.getLogger(__name__)

# ── File paths ────────────────────────────────────────────────────────────────

_DATA_DIR      = os.path.join(os.getcwd(), "data")
_SETTINGS_FILE = os.path.join(_DATA_DIR, "xadarr_settings.json")
_HISTORY_FILE  = os.path.join(_DATA_DIR, "xadarr_history.json")
_TRAKT_OUTBOX_FILE = os.path.join(_DATA_DIR, "xadarr_trakt_outbox.json")
# Same file activity_storage.py's save_watch_event()/get_last_watch() write/read
# (data/activity/watched.json) — read directly here rather than importing that
# module, since get_last_watch() only exposes the single latest event globally
# and this route needs the latest-per-series view of the whole rolling log.
_WATCHED_ACTIVITY_FILE = os.path.join(_DATA_DIR, "activity", "watched.json")

# ── Rule-processing dedup ─────────────────────────────────────────────────────
# Prevents triggering Sonarr rule processing more than once per watch session.
# Key: "{tmdb_id}:{season}:{episode}" or "{tmdb_id}:movie"
# Value: unix timestamp of when processing was triggered.
#
# File-backed, not a plain dict (2026-07-13 fix) — same reason _NOTIFICATIONS_FILE
# is file-backed (see comment near _store_notification): Episeerr runs under
# gunicorn with multiple worker processes, each its own Python memory. The
# progress webhook fires every ~30s during playback; whichever worker happens to
# handle each request has no way to know another worker already marked an
# episode processed, so every worker that sees a post-threshold progress ping
# independently re-triggered rule processing and re-fired the "rule.triggered"
# toast for the same episode all watch-session long (Joe: "watching Masters of
# the Air and getting way too many toasts about s1e2").
_PROCESSED_EPISODES_FILE = os.path.join(_DATA_DIR, "xadarr_processed_episodes.json")
_processed_lock = threading.Lock()


def _processed_episodes_load() -> Dict[str, float]:
    return _load_json(_PROCESSED_EPISODES_FILE, {})


def _processed_episodes_save(data: Dict[str, float]) -> None:
    # Prune entries older than 24h so this file doesn't grow forever — dedup
    # only needs to survive a single watch session, not accumulate across days.
    cutoff = time.time() - 86400
    pruned = {k: v for k, v in data.items() if v >= cutoff}
    _save_json(_PROCESSED_EPISODES_FILE, pruned)

_COMPLETION_THRESHOLD_DEFAULT = 85  # fallback if service config is missing
_STATIC_DIR       = os.path.join(os.path.dirname(__file__), "xadarr_static")
_WEB_CONFIG_FILE  = os.path.join(_DATA_DIR, "xadarr_web_config.json")
_WEBHOOK_LOG_FILE = os.path.join(_DATA_DIR, "xadarr_webhook_log.json")
_LOCK = threading.Lock()

# ── Blob (xadarr_settings.json) helpers ───────────────────────────────────────

_XW_PROFILE = "default"
_XW_SYNTHETIC_CATS = [
    {"id": "continue_watching", "title": "Continue Watching", "kind": "STANDARD", "sourceType": "PREINSTALLED"},
    {"id": "watchlist",         "title": "Watchlist",         "kind": "STANDARD", "sourceType": "PREINSTALLED"},
]
_XW_SYNTHETIC_IDS = {c["id"] for c in _XW_SYNTHETIC_CATS}
_XW_FRANCHISE_KW = {
    "marvel": "7153", "dc universe": "9714", "star wars": "1562",
    "james bond": "83", "harry potter": "116", "jurassic park": "803",
    "mission impossible": "585", "john wick": "199879", "the matrix": "133",
    "alien vs predator": "283", "pirates of the caribbean": "270",
    "terminator": "50969", "lord of the rings": "2382", "x-men": "7194",
    "hunger games": "8374", "avatar": "186574", "dune": "11166",
    "indiana jones": "695", "the godfather": "256", "transformers": "5765",
}
_XW_WEBHOOK_DEFAULTS = {
    "webhook_enabled": False,
    "webhook_urls": [],
    "webhook_interval_seconds": "30",
    "webhook_completion_percent": 80,
    "webhook_headers": {},
    "watchlist_api_enabled": False,
    "watchlist_api_port": "7979",
}
_XW_ALL_EVENTS = ["start", "pause", "resume", "stop", "progress", "watchlist.add", "watchlist.remove"]


def _xw_blob():
    blob = _load_json(_SETTINGS_FILE, {})
    profiles = blob.get("profiles", [])
    if not any(p.get("id") == _XW_PROFILE for p in profiles):
        profiles.insert(0, {"id": _XW_PROFILE, "name": "Default",
                             "avatarColor": 4294901760, "avatarId": 1})
        blob["profiles"] = profiles
        blob.setdefault("activeProfileId", _XW_PROFILE)
    return blob


def _xw_save_blob(blob: dict) -> None:
    """Persist a change Episeerr itself made to the shared Xadarr settings.

    Stamping `updatedAt` is the whole point. Xadarr devices arbitrate by it: on launch a
    device compares its own last-changed time against the server's and pushes only if it
    has something newer. Writing the blob without moving the stamp left every edit made
    here looking older than whatever a device last pushed, so the next device to open
    quietly overwrote it — a Plex server connection added through this UI survived barely
    a minute before a TV replaced it with its own copy, repeatedly, and the cause looked
    for a long time like a bug on the Android side.

    Only for Episeerr's own edits. A device's pushed payload goes through _save_settings()
    and must keep the stamp the device sent, which is what says when that device last
    actually changed something.
    """
    # Must be strictly newer than whatever is already there, not merely "now". Device clocks
    # are not in sync with this host — a TV here runs about two minutes fast — so a stamp it
    # wrote is already in the future, and stamping the real time would leave an edit made here
    # looking older than a change made before it. Take the later of now and one past the
    # existing value.
    previous = blob.get("updatedAt") or 0
    blob["updatedAt"] = max(int(time.time() * 1000), int(previous) + 1)
    blob["lan_sync_last_modified"] = blob["updatedAt"]
    _save_json(_SETTINGS_FILE, blob)


def _xw_pid(blob: dict) -> str:
    return blob.get("activeProfileId") or _XW_PROFILE


def _xw_connections(blob: dict) -> list:
    try:
        pid = _xw_pid(blob)
        raw = blob.get("profileSettingsById", {}).get(pid, {}).get("homeServerConnectionJson", "")
        return json.loads(raw).get("connections", []) if raw else []
    except Exception:
        return []


def _xw_set_connections(blob: dict, conns: list) -> None:
    pid = _xw_pid(blob)
    blob.setdefault("profileSettingsById", {}).setdefault(pid, {})
    blob["profileSettingsById"][pid]["homeServerConnectionJson"] = json.dumps({"connections": conns})


def _xw_iptv(blob: dict) -> dict:
    pid = _xw_pid(blob)
    profile_iptv = blob.get("iptvByProfile", {}).get(pid, {})
    m3u = profile_iptv.get("m3uUrl") or blob.get("iptvM3uUrl", "")
    epg = profile_iptv.get("epgUrl") or blob.get("iptvEpgUrl", "")
    return {"m3uUrl": m3u, "epgUrl": epg}


def _xw_set_iptv(blob: dict, m3u: str, epg: str) -> None:
    # Must merge onto the existing per-profile dict, not replace it. This is the one field this
    # legacy single-URL dashboard form edits; iptvByProfile[pid] also carries hiddenGroups,
    # favoriteChannels, playlists (the real multi-playlist array the app itself uses) and more --
    # a plain assignment here drops all of it. Confirmed live 2026-09-28: pressing "Save IPTV" on
    # this exact form wiped a 218-entry hiddenGroups list and every favorite, because this line
    # did exactly that.
    pid = _xw_pid(blob)
    profile = blob.setdefault("iptvByProfile", {}).setdefault(pid, {})
    profile["m3uUrl"] = m3u
    profile["epgUrl"] = epg
    blob["iptvM3uUrl"] = m3u
    blob["iptvEpgUrl"] = epg


def _xw_addons(blob: dict) -> list:
    pid = _xw_pid(blob)
    return blob.get("addonsByProfile", {}).get(pid, [])


def _xw_set_addons(blob: dict, addons: list) -> None:
    pid = _xw_pid(blob)
    blob.setdefault("addonsByProfile", {})[pid] = addons


def _xw_watchlist(blob: dict) -> list:
    pid = _xw_pid(blob)
    return blob.get("watchlistByProfile", {}).get(pid, [])


def _xw_set_watchlist(blob: dict, items: list) -> None:
    pid = _xw_pid(blob)
    blob.setdefault("watchlistByProfile", {})[pid] = items


def _xw_catalogues(blob: dict) -> list:
    pid = _xw_pid(blob)
    return blob.get("catalogsByProfile", {}).get(pid, [])


def _xw_set_catalogues(blob: dict, cats: list) -> None:
    pid = _xw_pid(blob)
    blob.setdefault("catalogsByProfile", {})[pid] = cats


def _xw_norm_media(mt: str) -> str:
    return "show" if (mt or "").lower() in ("tv", "series", "show") else "movie"


def _xw_watchlist_to_web(items: list) -> list:
    out = []
    for item in items:
        tmdb_id = item.get("tmdbId") or item.get("id")
        out.append({
            "id": tmdb_id, "tmdbId": tmdb_id,
            "title": item.get("title", ""),
            "mediaType": _xw_norm_media(item.get("mediaType", "movie")),
            "image": item.get("posterPath", ""),
            "posterPath": item.get("posterPath", ""),
            "backdropUrl": item.get("backdropPath", ""),
            "addedAt": item.get("addedAt"),
            "inWatchlist": True,
        })
    return out


def _xw_mark_watchlist(items: list) -> list:
    blob = _xw_blob()
    wl = _xw_watchlist(blob)
    wl_ids = {str(w.get("tmdbId") or w.get("id") or "") for w in wl}
    for item in items:
        item["inWatchlist"] = str(item.get("id", "")) in wl_ids
    return items


def _xw_trakt_refresh_token(blob: dict) -> Optional[str]:
    """Refresh this dashboard's own Trakt connection (traktTokens/trakt_client_id
    in the blob — separate from integrations/trakt.py's own connection) and
    persist the new tokens into the given (already-loaded) blob. Returns the
    new access token, or None if there's nothing to refresh with or the
    refresh call itself fails.
    """
    tokens = (blob.get("traktTokens") or {}).get(_XW_PROFILE, {})
    refresh_token = tokens.get("refreshToken")
    client_id = blob.get("trakt_client_id", "")
    client_secret = blob.get("trakt_client_secret", "")
    if not refresh_token or not client_id or not client_secret:
        return None
    try:
        r = _http.post(
            "https://api.trakt.tv/oauth/token",
            json={
                "refresh_token": refresh_token, "client_id": client_id,
                "client_secret": client_secret, "grant_type": "refresh_token",
            },
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        r.raise_for_status()
        tok = r.json()
        new_tokens = {
            "accessToken": tok.get("access_token"),
            "refreshToken": tok.get("refresh_token"),
            "expiresAt": int(time.time() * 1000) + tok.get("expires_in", 0) * 1000,
        }
        blob.setdefault("traktTokens", {})[_XW_PROFILE] = new_tokens
        return new_tokens["accessToken"]
    except Exception as exc:
        logger.warning(f"[Xadarr] Trakt token refresh failed: {exc}")
        return None


def _xw_trakt_request(blob: dict, method: str, path: str, json_body: dict = None):
    """Authenticated call against this dashboard's own Trakt connection
    (traktTokens/trakt_client_id in the blob — separate from
    integrations/trakt.py's own connection), refreshing reactively on a 401
    rather than trusting the stored expiresAt (observed holding a stale value
    in the wrong units — seconds vs. ms — for tokens saved by an older build;
    proactively refreshing on every call hits Trakt's aggressive refresh-
    endpoint rate limit fast). Raises on any failure, including "not
    connected" — callers decide whether to swallow or propagate.
    """
    tokens = (blob.get("traktTokens") or {}).get(_XW_PROFILE, {})
    access_token = tokens.get("accessToken")
    if not access_token:
        raise RuntimeError("Trakt not connected")
    client_id = blob.get("trakt_client_id", "")

    def _call(token: str):
        headers = {
            "Authorization": f"Bearer {token}",
            "trakt-api-key": client_id,
            "trakt-api-version": "2",
            "Content-Type": "application/json",
        }
        if method == "GET":
            return _http.get(f"https://api.trakt.tv/{path}", headers=headers, timeout=10)
        return _http.post(f"https://api.trakt.tv/{path}", json=json_body, headers=headers, timeout=10)

    r = _call(access_token)
    if r.status_code == 401:
        refreshed = _xw_trakt_refresh_token(blob)
        if refreshed:
            r = _call(refreshed)
    r.raise_for_status()
    return r


def _xw_trakt_outbox_load() -> list:
    return _load_json(_TRAKT_OUTBOX_FILE, [])


def _xw_trakt_outbox_enqueue(tmdb_id: int, media_type: str, add: bool) -> None:
    items = _xw_trakt_outbox_load()
    items.append({
        "tmdbId": tmdb_id, "mediaType": media_type, "add": add,
        "queuedAt": int(time.time() * 1000),
    })
    _save_json(_TRAKT_OUTBOX_FILE, items)


def _xw_flush_trakt_outbox(blob: dict) -> None:
    """Retry any watchlist pushes that failed at the time of the original
    add/remove. Runs opportunistically on every watchlist GET (mirrors the
    native app's own outbox, which flushes on its periodic/reconnect Trakt
    sync) — makes this dashboard's Trakt push as reliable as the app's, which
    matters once Trakt is treated as the cross-surface source of truth: a
    push that's silently lost here is indistinguishable from a real removal
    once anything reconciles against Trakt.
    """
    items = _xw_trakt_outbox_load()
    if not items:
        return
    remaining = []
    for item in items:
        try:
            key = "movies" if item.get("mediaType") == "movie" else "shows"
            body = {key: [{"ids": {"tmdb": item.get("tmdbId")}}]}
            path = "sync/watchlist" if item.get("add") else "sync/watchlist/remove"
            _xw_trakt_request(blob, "POST", path, body)
        except Exception as exc:
            logger.warning(f"[Xadarr] Trakt outbox retry failed for {item}: {exc}")
            remaining.append(item)
    if len(remaining) != len(items):
        _save_json(_TRAKT_OUTBOX_FILE, remaining)


def _xw_trakt_watchlist_push(blob: dict, tmdb_id: int, media_type: str, add: bool) -> None:
    """Push a watchlist add/remove to Trakt. Never raises — a Trakt failure
    here must not block the local watchlist write, same as the native Xadarr
    app's toggleWatchlist()/TraktOutboxRepository. Unlike a plain best-effort
    attempt, a failure here is queued (see _xw_trakt_outbox_enqueue) and
    retried on the next watchlist load instead of being silently dropped.
    """
    key = "movies" if media_type == "movie" else "shows"
    body = {key: [{"ids": {"tmdb": tmdb_id}}]}
    path = "sync/watchlist" if add else "sync/watchlist/remove"
    try:
        _xw_trakt_request(blob, "POST", path, body)
    except Exception as exc:
        logger.warning(
            f"[Xadarr] Trakt watchlist {'add' if add else 'remove'} failed for tmdb={tmdb_id}: {exc}"
        )
        _xw_trakt_outbox_enqueue(tmdb_id, media_type, add)


def _xw_reconcile_watchlist_with_trakt(blob: dict) -> list:
    """Make watchlistByProfile match Trakt's real watchlist exactly — Trakt is
    the single source of truth, this blob is a cache. Adds anything Trakt has
    that's missing locally (fetching title/poster from TMDB), drops anything
    local that Trakt no longer has. Never raises; if Trakt can't be reached
    (not connected, network error) returns the local list untouched rather
    than risk wiping it out over a transient failure.

    Safe to run unconditionally now that _xw_flush_trakt_outbox is called
    first on the same request — a push that failed at add/remove time gets
    one more chance to reach Trakt before this treats "not on Trakt" as
    ground truth. (Previously reverted 2026-07-11: reconciling against Trakt
    while pushes could be silently and permanently lost resurrected watchlist
    items the user had deliberately removed.)
    """
    try:
        r = _xw_trakt_request(blob, "GET", "sync/watchlist?extended=full")
        trakt_items = r.json()
    except Exception as exc:
        logger.warning(f"[Xadarr] Trakt watchlist fetch failed, skipping reconcile: {exc}")
        return _xw_watchlist(blob)

    trakt_keys = set()
    for entry in trakt_items:
        media_type = "movie" if entry.get("type") == "movie" else "show"
        obj = entry.get("movie") or entry.get("show") or {}
        tmdb_id = (obj.get("ids") or {}).get("tmdb")
        if tmdb_id:
            trakt_keys.add((media_type, tmdb_id))

    local = _xw_watchlist(blob)
    kept = [
        w for w in local
        if (_xw_norm_media(w.get("mediaType", "movie")), int(w.get("tmdbId") or w.get("id") or 0)) in trakt_keys
    ]
    local_keys = {
        (_xw_norm_media(w.get("mediaType", "movie")), int(w.get("tmdbId") or w.get("id") or 0))
        for w in local
    }
    missing = trakt_keys - local_keys
    changed = len(kept) != len(local)

    for media_type, tmdb_id in missing:
        endpoint = "/movie/" if media_type == "movie" else "/tv/"
        tmdb_data = _xw_tmdb(endpoint + str(tmdb_id)) or {}
        kept.insert(0, {
            "tmdbId": tmdb_id,
            "title": tmdb_data.get("title") or tmdb_data.get("name") or "",
            "mediaType": media_type,
            "posterPath": ("https://image.tmdb.org/t/p/w342" + tmdb_data["poster_path"])
                if tmdb_data.get("poster_path") else "",
            "backdropPath": ("https://image.tmdb.org/t/p/w780" + tmdb_data["backdrop_path"])
                if tmdb_data.get("backdrop_path") else "",
            "addedAt": int(time.time() * 1000),
            "sourceOrder": 0,
        })
        changed = True

    if changed:
        _xw_set_watchlist(blob, kept)
        _xw_save_blob(blob)
    return kept


def _xw_plex_configured() -> bool:
    try:
        from settings_db import get_plex_config
        cfg = get_plex_config()
        return bool(cfg and cfg.get("api_key"))
    except Exception:
        return False


_xw_plex_last_ok = {"ok": False}


def _xw_plex_watchlist_ok() -> bool:
    """True when the most recent Plex watchlist fetch ran against a configured Plex and succeeded."""
    return _xw_plex_last_ok["ok"]


def _xw_remove_from_plex_watchlist(tmdb_id: int, media_type: str) -> None:
    """Best-effort: drop a TMDB id from the real Plex watchlist (Xadarr remove)."""
    try:
        from settings_db import get_plex_config
        from integrations.plex import PlexIntegration
        cfg = get_plex_config()
        if not cfg or not cfg.get("api_key"):
            return
        plex = PlexIntegration()
        want = "show" if media_type in ("tv", "show", "series") else "movie"
        for raw in plex.fetch_watchlist(cfg["api_key"]):
            if str(raw.get("tmdb_id")) == str(tmdb_id) and (raw.get("type") == "show") == (want == "show"):
                ok, detail = plex.remove_from_watchlist(cfg["api_key"], str(raw.get("rating_key")))
                logger.info(f"[Xadarr] Plex watchlist remove tmdb {tmdb_id}: {ok} {detail[:80]}")
                return
    except Exception as exc:
        logger.warning(f"[Xadarr] Plex watchlist remove failed for tmdb {tmdb_id}: {exc}")


def _xw_add_to_plex_watchlist(tmdb_id: int, media_type: str, title: str) -> tuple:
    """Best-effort: add a TMDB id to the real Plex watchlist (Xadarr add)."""
    try:
        from settings_db import get_plex_config
        from integrations.plex import PlexIntegration
        cfg = get_plex_config()
        if not cfg or not cfg.get("api_key"):
            return False, "Plex not configured"
        plex = PlexIntegration()
        want = "tv" if media_type in ("tv", "show", "series") else "movie"
        ok, detail = plex.add_to_watchlist(cfg["api_key"], str(tmdb_id), want, title)
        logger.info(f"[Xadarr] Plex watchlist add tmdb {tmdb_id}: {ok} {detail[:80]}")
        return ok, detail
    except Exception as exc:
        logger.warning(f"[Xadarr] Plex watchlist add failed for tmdb {tmdb_id}: {exc}")
        return False, str(exc)


def _xw_fetch_plex_watchlist_items() -> list:
    """
    Live Plex watchlist, mapped into the same item shape watchlistByProfile
    entries use (posterPath/backdropPath as full TMDB URLs, tmdbId,
    mediaType "movie"/"show") — shared by the standalone /watchlist/plex
    route and web_get_watchlist()'s dashboard display, so both surfaces stay
    in sync automatically. Returns [] whenever Plex isn't configured or the
    fetch fails, so callers can treat that as "nothing to show" without a
    separate error branch — matches the /pending route's convention.
    """
    try:
        from settings_db import get_plex_config
        from integrations.plex import PlexIntegration
        _xw_plex_last_ok["ok"] = False
        plex_cfg = get_plex_config()
        if not plex_cfg or not plex_cfg.get("api_key"):
            return []
        _plex = PlexIntegration()
        raw_items = _plex.fetch_watchlist(plex_cfg["api_key"])
        _xw_plex_last_ok["ok"] = bool(getattr(_plex, "last_fetch_ok", False))
    except Exception as exc:
        logger.error(f"[Xadarr] Plex watchlist fetch failed: {exc}")
        return []

    items = []
    for raw in raw_items:
        tmdb_id = raw.get("tmdb_id")
        if not tmdb_id:
            continue
        try:
            tmdb_id = int(tmdb_id)
        except (TypeError, ValueError):
            continue
        media_type = "show" if raw.get("type") == "show" else "movie"
        tmdb_path = "/tv/" if media_type == "show" else "/movie/"
        tmdb_data = _xw_tmdb(tmdb_path + str(tmdb_id)) or {}
        items.append({
            "tmdbId": tmdb_id,
            "title": raw.get("title") or tmdb_data.get("title") or tmdb_data.get("name") or "",
            "mediaType": media_type,
            "posterPath": ("https://image.tmdb.org/t/p/w342" + tmdb_data["poster_path"])
                if tmdb_data.get("poster_path") else "",
            "backdropPath": ("https://image.tmdb.org/t/p/w780" + tmdb_data["backdrop_path"])
                if tmdb_data.get("backdrop_path") else "",
            "addedAt": None,
            "sourceOrder": 0,
        })
    return items


def _xw_tmdb(path: str, params: dict = None):
    blob = _load_json(_SETTINGS_FILE, {})
    key = blob.get("tmdb_api_key", "")
    if not key:
        try:
            from settings_db import get_service
            svc = get_service("tmdb", "default")
            if svc:
                key = svc.get("api_key", "")
        except Exception:
            pass
    if not key:
        return None
    p = {"api_key": key}
    if params:
        p.update(params)
    try:
        r = _http.get(f"https://api.themoviedb.org/3{path}", params=p, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def _xw_map_tmdb(item: dict, media_type: str = None) -> dict:
    mt = media_type or item.get("media_type", "movie")
    return {
        "id": item["id"],
        "title": item.get("title") or item.get("name", ""),
        "overview": item.get("overview", ""),
        "image": ("https://image.tmdb.org/t/p/w342" + item["poster_path"]) if item.get("poster_path") else "",
        "backdropUrl": ("https://image.tmdb.org/t/p/w780" + item["backdrop_path"]) if item.get("backdrop_path") else "",
        "mediaType": "show" if mt == "tv" else "movie",
        "year": (item.get("release_date") or item.get("first_air_date") or "")[:4],
        "rating": item.get("vote_average", 0),
        "popularity": item.get("popularity", 0),
        "inWatchlist": False,
    }


def _xw_row_visibility() -> dict:
    return _load_json(_WEB_CONFIG_FILE, {}).get("web_row_visibility", {})


def _xw_save_row_visibility(v: dict) -> None:
    cfg = _load_json(_WEB_CONFIG_FILE, {})
    cfg["web_row_visibility"] = v
    _save_json(_WEB_CONFIG_FILE, cfg)


def _xw_log_webhook(entry: dict) -> None:
    log = _load_json(_WEBHOOK_LOG_FILE, [])
    log.insert(0, entry)
    _save_json(_WEBHOOK_LOG_FILE, log[:100])


NEOLINK_RECORDINGS_DIR = Path(os.environ.get("NEOLINK_RECORDINGS_DIR", "/neolink-recordings"))

_neolink_token_cache = {"token": None, "fetched_at": 0.0}

# _sonarr_guide_schedule() cache -- that call fans out one Sonarr request per monitored
# series (Sonarr has no bulk per-episode endpoint), unlike _sonarr_calendar()'s single
# bulk call, so it shouldn't re-run on every guide load.
_GUIDE_SCHEDULE_TTL_SECONDS = 180
_guide_schedule_cache = {"data": None, "at": 0.0}
_movie_guide_cache = {"data": None, "at": 0.0}
_watch_next_cache = {"data": None, "at": 0.0}

# Neolink has no live-snapshot API (only event thumbnails), so camera grid tiles
# would otherwise show a stale frame from whenever the last motion event fired.
# Grab a real current frame off Neolink's RTSP restream via ffmpeg instead, cached
# briefly per camera so rapid repeat requests (grid re-render, polling) don't each
# spawn their own ffmpeg process.
_SNAPSHOT_CACHE_DIR = Path(tempfile.gettempdir()) / "xadarr_camera_snapshots"
_SNAPSHOT_TTL_SECONDS = 15


def _neolink_live_snapshot(camera_name: str, cfg: dict) -> Optional[bytes]:
    host = urlparse(cfg["url"]).hostname if cfg.get("url") else None
    if not host:
        return None
    _SNAPSHOT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = _SNAPSHOT_CACHE_DIR / f"{camera_name}.jpg"
    try:
        if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) < _SNAPSHOT_TTL_SECONDS:
            return cache_path.read_bytes()
    except Exception:
        pass
    rtsp_url = f"rtsp://{host}:8654/{camera_name}/subStream"
    tmp_path = cache_path.with_suffix(".jpg.tmp")
    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-rtsp_transport", "tcp", "-i", rtsp_url,
             "-frames:v", "1", "-q:v", "4", "-f", "mjpeg", str(tmp_path)],
            capture_output=True, timeout=6,
        )
        if result.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
            tmp_path.replace(cache_path)
            return cache_path.read_bytes()
    except Exception as e:
        logger.warning(f"[neolink] live snapshot grab failed for {camera_name}: {e}")
    finally:
        tmp_path.unlink(missing_ok=True)
    # Stale cache beats no image at all.
    try:
        return cache_path.read_bytes() if cache_path.exists() else None
    except Exception:
        return None


def _get_neolink_config(blob: dict = None) -> dict:
    if blob is None:
        blob = _load_json(_SETTINGS_FILE, {})
    return {
        "url": blob.get("neolink_url", "").rstrip("/"),
        "username": blob.get("neolink_username", ""),
        "password": blob.get("neolink_password", ""),
    }


def _neolink_login(cfg: dict) -> Optional[str]:
    try:
        r = _http.post(
            f"{cfg['url']}/api/auth/login",
            json={"username": cfg["username"], "password": cfg["password"]},
            timeout=8,
        )
        r.raise_for_status()
        token = r.json().get("token")
        if token:
            _neolink_token_cache["token"] = token
            _neolink_token_cache["fetched_at"] = time.time()
        return token
    except Exception as e:
        logger.warning(f"[neolink] login failed: {e}")
        return None


def _neolink_token(cfg: dict, force_refresh: bool = False) -> Optional[str]:
    stale = (time.time() - _neolink_token_cache["fetched_at"]) > 3600
    if force_refresh or not _neolink_token_cache["token"] or stale:
        return _neolink_login(cfg)
    return _neolink_token_cache["token"]


def _neolink_get(cfg: dict, path: str, timeout: int = 8):
    """GET against Neolink's API, re-logging in once on a 401."""
    token = _neolink_token(cfg)
    if not token:
        return None
    r = _http.get(f"{cfg['url']}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    if r.status_code == 401:
        token = _neolink_token(cfg, force_refresh=True)
        if not token:
            return None
        r = _http.get(f"{cfg['url']}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    r.raise_for_status()
    return r


def _xw_detect_server(server_url: str) -> str:
    try:
        r = _http.get(server_url.rstrip("/") + "/System/Info/Public", timeout=6)
        if r.ok:
            name = r.json().get("ProductName", "")
            return "EMBY" if "emby" in name.lower() else "JELLYFIN"
    except Exception:
        pass
    return "UNKNOWN"


def _xw_auth_jf_emby(server_url: str, username: str, password: str) -> dict:
    url = server_url.rstrip("/") + "/Users/AuthenticateByName"
    headers = {
        "Content-Type": "application/json",
        "X-Emby-Authorization": (
            'MediaBrowser Client="Xadarr", Device="Episeerr", '
            'DeviceId="episeerr-xadarr-web", Version="1.0"'
        ),
    }
    r = _http.post(url, json={"Username": username, "Pw": password}, headers=headers, timeout=10)
    r.raise_for_status()
    data = r.json()
    try:
        info = _http.get(server_url.rstrip("/") + "/System/Info/Public", timeout=6).json()
        server_name = info.get("ServerName", "")
    except Exception:
        server_name = ""
    return {
        "accessToken": data["AccessToken"],
        "userId": data["User"]["Id"],
        "userName": data["User"].get("Name", username),
        "serverName": server_name,
        "serverId": data.get("ServerId", ""),
    }


def _xw_test_plex(server_url: str, token: str) -> dict:
    r = _http.get(
        server_url.rstrip("/") + "/identity",
        headers={"X-Plex-Token": token, "Accept": "application/json"},
        timeout=6,
    )
    r.raise_for_status()
    data = r.json().get("MediaContainer", {})
    return {
        "serverName": data.get("friendlyName", "Plex"),
        "serverId": data.get("machineIdentifier", ""),
        "collections": _xw_plex_sections(server_url, token),
    }


def _xw_plex_sections(server_url: str, token: str) -> list:
    """
    The Plex server's libraries, in the shape Xadarr stores under a connection's "collections".

    Xadarr fills this in itself only when a server is added through the app; a connection that
    arrives from the sync server keeps whatever list came with it. Saving an empty one meant the
    Movies and Shows rows had no library to read and simply showed nothing, with the connection
    itself looking perfectly healthy. Photo libraries are skipped — Xadarr has no use for them.
    """
    try:
        r = _http.get(
            server_url.rstrip("/") + "/library/sections",
            headers={"X-Plex-Token": token, "Accept": "application/json"},
            timeout=8,
        )
        r.raise_for_status()
        return [
            {
                "id": str(d.get("key")),
                "name": d.get("title") or f"Library {d.get('key')}",
                "type": d.get("type") or "",
                "enabled": d.get("type") in ("movie", "show"),
            }
            for d in r.json().get("MediaContainer", {}).get("Directory", [])
            if d.get("key") is not None and d.get("type") != "photo"
        ]
    except Exception as exc:  # a library list is a bonus, never a reason to fail the connect
        logger.warning("Could not read Plex libraries from %s: %s", server_url, exc)
        return []

# ── Outbound xadarr-server webhooks ───────────────────────────────────────────

def _get_xadarr_server_url() -> Optional[str]:
    """Return the configured xadarr-server base URL, or None if not set."""
    try:
        from settings_db import get_service
        svc = get_service('xadarr', 'default')
        if svc and svc.get('url'):
            return svc['url'].rstrip('/')
    except Exception as exc:
        logger.debug(f"[Xadarr] Could not read server URL: {exc}")
    return None


def fire_xadarr_webhook(event: str, payload: dict) -> None:
    """POST an event to xadarr-server's inbound webhook in a background thread.

    Always stores locally first so the on-device toast poll sees the event even
    when no separate xadarr-server is configured (the common case for Episeerr
    users, who sync directly against this Episeerr instance)."""
    notify_xadarr_event(event, payload)

    server_url = _get_xadarr_server_url()
    if not server_url:
        return

    def _post():
        try:
            body = {"event": event, **payload}
            _http.post(
                f"{server_url}/api/integration/xadarr/webhook",
                json=body,
                timeout=5,
            )
            logger.debug(f"[Xadarr] Fired webhook {event} to {server_url}")
        except Exception as exc:
            logger.debug(f"[Xadarr] Webhook {event} failed: {exc}")

    threading.Thread(target=_post, daemon=True).start()

# ── SSE player-state broadcast ────────────────────────────────────────────────

_sse_queues: list = []
_sse_lock = threading.Lock()
_player_state: dict = {
    "isPlaying": False, "isPaused": False,
    "title": "", "episodeTitle": "",
    "overview": "", "positionMs": 0, "durationMs": 0,
    "streamUrl": "", "isLive": False,
}


def _broadcast_player_state() -> None:
    payload = "data: " + json.dumps(_player_state) + "\n\n"
    with _sse_lock:
        dead = []
        for q in _sse_queues:
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _sse_queues.remove(q)


# ── Commercial watch: learn a channel's logo while a TV watches it ─────────────────────────────
# Joe, 2026-12-18: starting a watch mid-commercial on a channel with no saved logo is blind until
# the show returns. Dispatcharr's channel_start webhook -> after BW_LEARN_AFTER s still on it, run
# breakwatch.py in learn-only mode through the same proxy (shares the TV's provider connection),
# until the logo is saved. Stops the moment no TV is left on the channel (else it alone would hold
# the provider connection open), when a real watch starts, or after BW_LEARN_MAX s.
_BW_ROOT = Path(tempfile.gettempdir()) / "breakwatch"
_BW_CACHE = "/app/config/breakwatch_masks.json"
_BW_UA = "episeerr-breakwatch"
BW_LEARN_AFTER = 60
BW_LEARN_MAX = 3 * 3600   # it also learns break lengths now, so it runs as long as the TV stays
_bw_learn_lock = threading.Lock()
_bw_learning: Dict[str, str] = {}


def _bw_cached(name: str) -> bool:
    """Nothing left to learn: logo saved and enough whole breaks seen for its usual length."""
    try:
        with open(_BW_CACHE) as f:
            e = json.load(f).get(name) or {}
        return bool(e.get("mask")) and len(e.get("breaks") or []) >= 5
    except Exception:
        return False


def _bw_watch_running() -> bool:
    for pf in _BW_ROOT.glob("*/pids.json"):
        if pf.parent.name == "_learn":
            continue
        try:
            for pid in json.loads(pf.read_text()):
                os.kill(int(pid), 0)
                return True
        except Exception:
            pass
    return False


def _bw_viewers(base_url: str, api_key: str, channel_id: str) -> Optional[int]:
    """TV clients (not our own ffmpeg) on the channel; None if Dispatcharr didn't answer."""
    try:
        import requests
        r = requests.get(f"{base_url.rstrip('/')}/proxy/ts/status", headers={"X-Api-Key": api_key}, timeout=5)
        if not r.ok:
            return None
        for ch in r.json().get("channels", []):
            if ch.get("channel_id") == channel_id:
                return sum(1 for c in ch.get("clients", []) if _BW_UA not in (c.get("user_agent") or ""))
        return 0
    except Exception:
        return None


def _bw_group_cpu(pgid: int) -> float:
    """CPU seconds used so far by every process in the learner's group (python + ffmpeg)."""
    tick = os.sysconf("SC_CLK_TCK")
    total = 0.0
    for st in Path("/proc").glob("[0-9]*/stat"):
        try:
            f = st.read_text().rsplit(")", 1)[1].split()
            if int(f[2]) == pgid:
                total += (int(f[11]) + int(f[12])) / tick
        except Exception:
            pass
    return total


# Off 2026-12-18: Joe chose a PiP on the TV over logo detection ("I see with my own eyes").
# Kept, with the watch routes, in case he wants detection back -- flip to True.
BW_LEARN_ENABLED = False


def breakwatch_learn_on_start(channel_id: str, channel_name: str, base_url: str, api_key: str) -> None:
    if not BW_LEARN_ENABLED:
        return
    name = (channel_name or "").strip()
    if not channel_id or not name or not base_url or _bw_cached(name):
        return
    with _bw_learn_lock:
        if _bw_learning:          # one learner at a time
            return
        _bw_learning[channel_id] = name

    def _run():
        proc = None
        try:
            time.sleep(BW_LEARN_AFTER)            # surfing past doesn't count
            if not _bw_viewers(base_url, api_key, channel_id) or _bw_watch_running() or _bw_cached(name):
                return
            d = _BW_ROOT / "_learn"
            d.mkdir(parents=True, exist_ok=True)
            hb = d / "heartbeat"
            hb.touch()
            script = str(Path(__file__).resolve().parent.parent / "breakwatch.py")
            url = f"{base_url.rstrip('/')}/proxy/ts/stream/{channel_id}"
            proc = subprocess.Popen(
                [sys.executable, script, url, str(d / "state"), str(hb), _BW_CACHE, name],
                env={**os.environ, "BREAKWATCH_LEARN_ONLY": "1"},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            logger.info(f"[Xadarr] breakwatch learning logo for {name!r}")
            t0, misses, why, cpu = time.time(), 0, "learned logo + break length", 0.0
            while proc.poll() is None:
                time.sleep(5)
                hb.touch()
                cpu = max(cpu, _bw_group_cpu(proc.pid))
                v = _bw_viewers(base_url, api_key, channel_id)
                misses = misses + 1 if v is None else 0
                if v == 0 or misses >= 3:
                    why = "TV left"
                elif _bw_watch_running():
                    why = "watch started"
                elif time.time() - t0 > BW_LEARN_MAX:
                    why = "time limit"
                else:
                    continue
                break
            secs = max(1.0, time.time() - t0)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, 15)
                except Exception:
                    pass
            elif not _bw_cached(name):
                why = "stream ended"
            logger.info(f"[Xadarr] breakwatch learn {name!r}: {why} after {secs:.0f}s, "
                        f"cpu {100 * cpu / secs:.0f}% of one core")
        except Exception as exc:
            logger.warning(f"[Xadarr] breakwatch learn {name!r} failed: {exc}")
        finally:
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, 9)
                except Exception:
                    pass
            with _bw_learn_lock:
                _bw_learning.pop(channel_id, None)

    threading.Thread(target=_run, daemon=True, name="breakwatch-learn").start()


def broadcast_episeerr_event(entry: dict) -> None:
    payload = "event: episeerr\ndata: " + json.dumps(entry) + "\n\n"
    with _sse_lock:
        dead = []
        for q in _sse_queues:
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _sse_queues.remove(q)


# ── Generic notification queue ────────────────────────────────────────────────
# Mirrors xadarr-server's /api/notify implementation so on-device toast polling
# (NotificationPollManager, 60s poll of {sync_server}/api/notify/recent) works
# the same way whether a device's configured sync server is Episeerr or
# xadarr-server. Needed for users who don't run Episeerr at all — this endpoint
# is backend-agnostic, not Episeerr-specific.
#
# File-backed, not an in-memory list: Episeerr runs under gunicorn with
# multiple worker processes (each its own Python memory), so a POST landing on
# one worker and a poll GET landing on another would see nothing with a plain
# in-process deque — confirmed empty on first deploy. A shared JSON file (same
# pattern as _HISTORY_FILE/_WEBHOOK_LOG_FILE elsewhere in this module) is
# visible to every worker.

_NOTIFICATIONS_FILE = os.path.join(_DATA_DIR, "xadarr_notifications.json")

_XADARR_EVENT_TYPE_MAP = {
    "episode.grabbed": "grab",
    "episode.ready": "ready",
    "rule.triggered": "info",
    "rule.assigned": "info",
    "watchlist.requested": "info",
    "channel.failover": "warning",
}


def _make_notification(source: str, title: str, message: Optional[str], notif_type: str) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": source,
        "title": title,
        "message": message or "",
        "type": notif_type,
    }


def _store_notification(entry: dict) -> None:
    with _LOCK:
        notifications = _load_json(_NOTIFICATIONS_FILE, [])
        notifications.insert(0, entry)
        _save_json(_NOTIFICATIONS_FILE, notifications[:100])
    payload = "event: notification\ndata: " + json.dumps(entry) + "\n\n"
    with _sse_lock:
        dead = []
        for q in _sse_queues:
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _sse_queues.remove(q)


_NOTIFY_DEDUP_FILE = os.path.join(_DATA_DIR, "xadarr_notify_dedup.json")
_notify_dedup_lock = threading.Lock()
_NOTIFY_DEDUP_COOLDOWN = 1800  # 30 min
_NOTIFY_DEDUP_EVENTS = {"episode.grabbed", "episode.ready"}


def _notify_dedup_should_fire(event: str, key: str) -> bool:
    # rule.triggered already has its own per-session dedup (_PROCESSED_EPISODES_FILE
    # above). grabbed/ready toasts had none — confirmed 2026-07-13/14 that Sonarr
    # re-fires its Grab webhook for the SAME episode many times in a short burst
    # when a release keeps failing to import (Masters of the Air, then Lioness
    # S1E2: 6 grabs in ~8 minutes, Joe: "too many toast messages"). Collapse
    # repeats within a cooldown window into one toast rather than suppressing
    # forever — a genuinely still-stuck download should resurface occasionally,
    # not vanish.
    if event not in _NOTIFY_DEDUP_EVENTS:
        return True
    with _notify_dedup_lock:
        data = _load_json(_NOTIFY_DEDUP_FILE, {})
        now = time.time()
        data = {k: v for k, v in data.items() if now - v < 86400}
        last = data.get(key)
        if last is not None and now - last < _NOTIFY_DEDUP_COOLDOWN:
            _save_json(_NOTIFY_DEDUP_FILE, data)
            return False
        data[key] = now
        _save_json(_NOTIFY_DEDUP_FILE, data)
        return True


def notify_xadarr_event(event: str, payload: dict) -> None:
    """Store an Episeerr-originated event (grab/ready/rule/watchlist/failover)
    into the generic notification queue so it shows as an on-device toast —
    independent of fire_xadarr_webhook, which only fires when a separate
    xadarr-server instance is configured under Services."""
    title = str(payload.get("title") or "Unknown")
    season = payload.get("season")
    episode = payload.get("episode")

    if not _notify_dedup_should_fire(event, f"{event}:{title}:{season}:{episode}"):
        return

    message = payload.get("rule") or (
        f"S{season:02d}E{episode:02d}" if season and episode else None
    )
    entry = _make_notification(
        source="Episeerr",
        title=title,
        message=message,
        notif_type=_XADARR_EVENT_TYPE_MAP.get(event, "info"),
    )
    _store_notification(entry)


# ── JSON file helpers ─────────────────────────────────────────────────────────

def _load_json(path: str, default):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return default


def _save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _load_settings() -> Optional[dict]:
    with _LOCK:
        try:
            if not os.path.exists(_SETTINGS_FILE):
                return None
            with open(_SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.error(f"[Xadarr] Failed to load settings: {exc}")
            return None


def _hidden_groups_signature(blob) -> tuple:
    try:
        return tuple(sorted(
            (pid, tuple(sorted(p.get("hiddenGroups") or [])))
            for pid, p in ((blob or {}).get("iptvByProfile") or {}).items() if isinstance(p, dict)
        ))
    except Exception:
        return ()


def _save_settings(data: dict) -> bool:
    """Persist the blob, stamping a monotonic syncVersion on every save.

    Replaces client-supplied `updatedAt` (wall-clock time) as the thing devices arbitrate
    sync conflicts against. Wall-clock arbitration assumes every device's clock agrees with
    reality, which is false on this network -- a TV here runs ~2 minutes fast, and the host
    itself has run with a dead-NTP clock before. A device with a skewed-forward clock can
    claim to be "newest" and win against a real, more recent edit no matter what either side
    actually contains. `syncVersion` sidesteps this: it only increments by 1 per real save,
    server-side, so accepting or rejecting a write never depends on any device's notion of
    "now" -- see the version check in put_settings(). Read here without going through
    _load_settings() (which also takes _LOCK) to avoid deadlocking against ourselves.
    """
    with _LOCK:
        try:
            os.makedirs(_DATA_DIR, exist_ok=True)
            previous_version = 0
            try:
                if os.path.exists(_SETTINGS_FILE):
                    with open(_SETTINGS_FILE, "r", encoding="utf-8") as f:
                        previous_version = int((json.load(f) or {}).get("syncVersion") or 0)
            except Exception:
                previous_version = 0
            data["syncVersion"] = previous_version + 1
            with open(_SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            return True
        except Exception as exc:
            logger.error(f"[Xadarr] Failed to save settings: {exc}")
            return False


def _default_home_layout() -> dict:
    """
    Default home_layout.hero/footer for a profile with nothing stored yet.
    Mirrors HomeLayoutRepository on the TV app and xadarr-server's
    _default_home_layout() — same "homeLayoutByProfile" blob key so a change
    on either sync backend round-trips identically. Rows/nav already have
    homes (catalogsByProfile / navSectionsByProfile) — this is only for the
    two zones that didn't.
    """
    return {
        "hero": {"type": "live_resume", "actions": ["watch", "guide"]},
        "footer": {"type": "apps_catalog"},
    }


def _get_completion_threshold() -> float:
    try:
        from settings_db import get_service
        svc = get_service('xadarr', 'default')
        if svc and svc.get('config'):
            return float(svc['config'].get('progress_threshold', _COMPLETION_THRESHOLD_DEFAULT))
    except Exception:
        pass
    return _COMPLETION_THRESHOLD_DEFAULT


def _trigger_rule_processing(title: str, tmdb_id: str, season, episode) -> None:
    """
    Identify the Sonarr series and spawn media_processor.py to apply next-episode rules.
    Mirrors the flow in integrations/tautulli.py::process_watch_event().
    """
    try:
        from media_processor import get_series_id
        series_id = get_series_id(title, None, tmdb_id)
        if not series_id:
            logger.warning(f"[Xadarr] Could not find Sonarr series ID for '{title}' (tmdb={tmdb_id})")
            return

        logger.debug(f"[Xadarr] Found Sonarr series_id={series_id} for '{title}'")

        final_rule = None
        try:
            from episeerr import load_config, save_config
            from episeerr_utils import reconcile_series_drift
            config = load_config()
            final_rule, modified = reconcile_series_drift(series_id, config)
            if modified:
                save_config(config)
            logger.debug(f"[Xadarr] Rule for series {series_id}: {final_rule}")
        except Exception as drift_err:
            logger.warning(f"[Xadarr] Drift reconciliation skipped: {drift_err}")

        temp_dir = os.path.join(os.getcwd(), "temp")
        os.makedirs(temp_dir, exist_ok=True)
        payload = {
            "server_title":      title,
            "server_season_num": season,
            "server_ep_num":     episode,
            "themoviedb_id":     tmdb_id,
            "sonarr_series_id":  series_id,
            "rule":              final_rule,
        }
        temp_path = os.path.join(temp_dir, "data_from_server.json")
        with open(temp_path, "w") as fh:
            json.dump(payload, fh)

        result = subprocess.run(
            ["python3", os.path.join(os.getcwd(), "media_processor.py")],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            logger.error(f"[Xadarr] media_processor failed (rc={result.returncode}): {result.stderr}")
        else:
            logger.info(f"[Xadarr] Rule processing complete for '{title}' S{season}E{episode}")
            if result.stdout:
                logger.debug(f"[Xadarr] media_processor stdout: {result.stdout[:500]}")
            fire_xadarr_webhook("rule.triggered", {
                "title": title,
                "season": season,
                "episode": episode,
                "rule": final_rule,
            })

    except Exception as exc:
        logger.error(f"[Xadarr] _trigger_rule_processing error: {exc}", exc_info=True)


# ══════════════════════════════════════════════════════════════════════════════
#  Integration class
# ══════════════════════════════════════════════════════════════════════════════

class XadarrIntegration(ServiceIntegration):

    # ── Metadata ──────────────────────────────────────────────────────────────

    @property
    def service_name(self) -> str:
        return "xadarr"

    @property
    def display_name(self) -> str:
        return "Xadarr"

    @property
    def description(self) -> str:
        return "Android TV media hub — settings sync and playback events"

    @property
    def icon(self) -> str:
        return ""

    @property
    def category(self) -> str:
        return "utility"

    @property
    def default_port(self) -> int:
        return 7979  # Xadarr's LAN watchlist server port

    def get_setup_fields(self):
        return [
            {
                "name":        "url",
                "label":       "Xadarr Sync-Server URL",
                "type":        "url",
                "placeholder": "http://192.168.x.x:7979",
                "required":    False,
                "help_text":   (
                    "LAN URL of your xadarr-server (port 7979). "
                    "Used for the dashboard quick-link."
                ),
            },
            {
                "name":        "progress_threshold",
                "label":       "Progress Threshold (%)",
                "type":        "text",
                "placeholder": "50",
                "required":    False,
                "help_text":   (
                    "Minimum watch % before Episeerr triggers next-episode rule processing. "
                    "Should match or be lower than the completion % configured in the Xadarr app / sync-server settings."
                ),
            },
        ]

    # ── Connection test (not used by Xadarr; satisfies base class) ─────────────

    def test_connection(self, url: str, api_key: str) -> Tuple[bool, str]:
        return True, "Xadarr connects to Episeerr, not the other way around."

    def get_dashboard_stats(self, url: str, api_key: str) -> Dict[str, Any]:
        settings = _load_settings()
        if not settings:
            return {"profiles": 0, "last_sync": None}
        profiles = settings.get("profiles") or []
        updated_at = settings.get("updatedAt")
        last_sync = None
        if updated_at:
            try:
                last_sync = datetime.fromtimestamp(updated_at / 1000, tz=timezone.utc).isoformat()
            except Exception:
                pass
        return {"profiles": len(profiles), "last_sync": last_sync}

    def get_dashboard_widget(self) -> Dict[str, Any]:
        settings = _load_settings()
        profiles = len((settings or {}).get("profiles") or [])
        return {
            "title":       self.display_name,
            "description": self.description,
            "icon":        self.icon,
            "stats":       [{"label": "Profiles", "value": profiles}],
            "status":      "connected" if settings else "not_configured",
        }

    # ── Flask blueprint ───────────────────────────────────────────────────────

    def create_blueprint(self) -> Blueprint:
        bp = Blueprint(
            "xadarr_integration", __name__,
            url_prefix="/api/integration/xadarr",
        )

        # ── GET /status ───────────────────────────────────────────────────────
        @bp.route("/status", methods=["GET"])
        def status():
            """
            Health check — Xadarr calls this to verify the server is reachable
            before saving the sync server URL or adding the Episeerr addon.
            """
            settings = _load_settings()
            profiles = len((settings or {}).get("profiles") or []) if settings else 0
            return jsonify({
                "status": "ok",
                "service": "episeerr",
                "xadarr_profiles": profiles,
                "settings_present": settings is not None,
            }), 200

        # ── Commercial watch: "tell me when this is back" (breakwatch.py) ───────────────────────────────
        # Joe, 2026-12-17: watching two shows, flipping at commercials -- tell him
        # when the other one is back. One watcher process per channel of the pair
        # (own session, survives gunicorn worker restarts); the TV polls /status
        # every ~2s, which is also the heartbeat -- a watcher exits on its own 3 min
        # after the TV stops polling, so a provider connection can't leak.
        _bw_root = Path(tempfile.gettempdir()) / "breakwatch"
        _bw_cache = "/app/config/breakwatch_masks.json"

        def _bw_dir(device: str) -> Path:
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", device or "default")[:64]
            return _bw_root / safe

        def _bw_allowed(url: str) -> bool:
            # Only shared/local sources: Dispatcharr's proxy (shares one provider
            # connection per channel) or the HDHomeRun. Never a raw provider URL.
            p = urlparse(url or "")
            return p.scheme in ("http", "https") and ("/proxy/" in p.path or p.port == 5004)

        def _bw_stop(d: Path):
            pids = d / "pids.json"
            try:
                for pid in json.loads(pids.read_text()):
                    try:
                        os.killpg(int(pid), 15)
                    except Exception:
                        pass
            except Exception:
                pass
            for f in d.glob("*"):
                try:
                    f.unlink()
                except Exception:
                    pass

        @bp.route("/breakwatch/start", methods=["POST"])
        def breakwatch_start():
            body = request.get_json(silent=True) or {}
            device = body.get("device") or request.remote_addr
            channels = [c for c in (body.get("channels") or []) if isinstance(c, dict)][:2]
            # One channel = "tell me when this is back"; two = the original swap pair.
            if not channels or not all(_bw_allowed(c.get("url")) for c in channels):
                return jsonify({"ok": False, "error": "need Dispatcharr/HDHomeRun channels"}), 400
            d = _bw_dir(device)
            _bw_stop(d)
            d.mkdir(parents=True, exist_ok=True)
            hb = d / "heartbeat"
            hb.touch()
            script = str(Path(__file__).resolve().parent.parent / "breakwatch.py")
            pids = []
            for i, c in enumerate(channels):
                key = (c.get("name") or c.get("id") or "").strip()
                proc = subprocess.Popen(
                    [sys.executable, script, c["url"], str(d / f"{i}.state"), str(hb), _bw_cache, key],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                )
                pids.append(proc.pid)
            (d / "pids.json").write_text(json.dumps(pids))
            (d / "pair.json").write_text(json.dumps([{"id": c.get("id"), "name": c.get("name")} for c in channels]))
            logger.info(f"[Xadarr] breakwatch started for {device}: {[c.get('name') for c in channels]}")
            return jsonify({"ok": True})

        @bp.route("/breakwatch/status", methods=["GET"])
        def breakwatch_status():
            d = _bw_dir(request.args.get("device") or request.remote_addr)
            try:
                pair = json.loads((d / "pair.json").read_text())
            except Exception:
                return jsonify({"active": False})
            (d / "heartbeat").touch()
            out = []
            for i, c in enumerate(pair):
                try:
                    st = json.loads((d / f"{i}.state").read_text())
                except Exception:
                    st = {"state": "unknown"}
                out.append({**c, "state": st.get("state", "unknown"), "since": st.get("since"), "error": st.get("error"),
                            "noLogo": bool(st.get("noLogo")), "overdue": bool(st.get("overdue")),
                            "typical": st.get("typical")})
            return jsonify({"active": True, "channels": out, "now": time.time()})

        @bp.route("/breakwatch/stop", methods=["POST"])
        def breakwatch_stop():
            body = request.get_json(silent=True) or {}
            _bw_stop(_bw_dir(body.get("device") or request.remote_addr))
            return jsonify({"ok": True})

        # ── GET /pending ──────────────────────────────────────────────────────────
        @bp.route("/pending", methods=["GET"])
        def get_pending():
            """
            Return series currently awaiting rule selection (episeerr_select state).
            Used by xadarr-server to show pending badges and by the TV app rule picker.
            """
            try:
                from settings_db import get_all_pending_requests
                rows = get_all_pending_requests()
            except Exception as exc:
                logger.error(f"[Xadarr] /pending DB error: {exc}")
                return jsonify([]), 200

            items = []
            for row in rows:
                tmdb_id = row.get("tmdb_id")
                poster = None
                if tmdb_id:
                    try:
                        from settings_db import get_service
                        tmdb_svc = get_service("tmdb", "default")
                        if tmdb_svc and tmdb_svc.get("api_key"):
                            r = _http.get(
                                f"https://api.themoviedb.org/3/tv/{tmdb_id}",
                                params={"api_key": tmdb_svc["api_key"]},
                                timeout=5,
                            )
                            if r.ok and r.json().get("poster_path"):
                                poster = "https://image.tmdb.org/t/p/w342" + r.json()["poster_path"]
                    except Exception:
                        pass

                items.append({
                    "id":       row.get("id"),
                    "seriesId": row.get("series_id"),
                    "title":    row.get("title", ""),
                    "tmdbId":   tmdb_id,
                    "tvdbId":   row.get("tvdb_id"),
                    "poster":   poster,
                    "createdAt": row.get("created_at"),
                })

            return jsonify(items), 200

        # ── GET /recently-watched ────────────────────────────────────────────────
        @bp.route("/recently-watched", methods=["GET"])
        def get_recently_watched():
            """
            Latest watch event per series from the 7-day rolling activity log
            (data/activity/watched.json, written by activity_storage.save_watch_event()
            on Tautulli/Jellyfin watch webhooks — cross-service, not Plex-only counters).
            Used by Xadarr's Shows screen for a Continue Watching row; series_title is
            matched client-side against the user's live Plex library by title.
            """
            events = _load_json(_WATCHED_ACTIVITY_FILE, [])
            latest_by_series: Dict[Any, Dict[str, Any]] = {}
            for e in events:
                sid = e.get("series_id")
                if sid is None:
                    continue
                if sid not in latest_by_series or e.get("timestamp", 0) > latest_by_series[sid].get("timestamp", 0):
                    latest_by_series[sid] = e
            items = sorted(latest_by_series.values(), key=lambda e: e.get("timestamp", 0), reverse=True)
            return jsonify([{
                "seriesTitle": e.get("series_title", ""),
                "season": e.get("season"),
                "episode": e.get("episode"),
                "timestamp": e.get("timestamp"),
                "backdropUrl": e.get("backdrop_url"),
            } for e in items]), 200

        # ── GET /watchlist/plex ──────────────────────────────────────────────────
        @bp.route("/watchlist/plex", methods=["GET"])
        def get_plex_watchlist():
            """
            Live Plex watchlist, TMDB-shaped, for Xadarr's Watchlist row —
            same shared helper web_get_watchlist() uses when Plex is configured,
            so this route and the dashboard never drift out of sync. Returns []
            (not an error) whenever Plex isn't configured or the fetch fails.
            """
            items = _xw_fetch_plex_watchlist_items()
            resp = jsonify([
                {
                    "id": it["tmdbId"],
                    "tmdbId": it["tmdbId"],
                    "title": it["title"],
                    "mediaType": it["mediaType"],
                    "posterPath": it["posterPath"],
                    "backdropPath": it["backdropPath"],
                    "addedAt": it["addedAt"],
                }
                for it in items
            ])
            # Tells Xadarr this list is authoritative (Plex configured + fetched), so the
            # app replaces its local cache with it rather than falling back to stale data.
            resp.headers["X-Plex-Watchlist"] = "ok" if _xw_plex_watchlist_ok() else "unavailable"
            return resp, 200

        # ── GET /settings ─────────────────────────────────────────────────────
        @bp.route("/settings", methods=["GET"])
        def get_settings():
            """
            Return the full Xadarr settings blob.
            Xadarr calls this on new-device setup to restore all settings.
            Returns 404 if no settings have been saved yet.
            """
            data = _load_settings()
            if data is None:
                return jsonify({"error": "No settings saved yet"}), 404
            # One-time backfill: a profile with no stored homeLayoutByProfile
            # entry gets the default persisted, matching xadarr-server. Not
            # load-bearing for the TV app (it defaults locally too) — just
            # keeps the on-disk blob complete for direct inspection.
            profiles = data.get("profiles") or []
            if profiles:
                by_profile = data.setdefault("homeLayoutByProfile", {})
                changed = False
                for profile in profiles:
                    pid = profile.get("id")
                    if pid and pid not in by_profile:
                        by_profile[pid] = _default_home_layout()
                        changed = True
                if changed:
                    _save_settings(data)

            # Plex is the watchlist, when Plex is configured.
            #
            # The app has been rendering watchlistByProfile — a list built around Trakt, which
            # Joe no longer uses. Xadarr pushes additions to the real Plex watchlist but never
            # read it back, so the two drifted apart the moment anything was added or removed on
            # the Plex side, and anything watchlisted before the Plex push existed was local-only.
            # Episeerr's own dashboard already prefers Plex here (see web_get_watchlist); this
            # gives the app the same list rather than leaving it the odd one out.
            #
            # Only overwrites when Plex actually returns something: an empty answer is far more
            # likely to be a token or network problem than a genuinely empty watchlist, and
            # wiping the list on a bad round trip would be its own bug.
            if _xw_plex_configured():
                try:
                    plex_items = _xw_fetch_plex_watchlist_items()
                    if plex_items:
                        by_profile = data.setdefault("watchlistByProfile", {})
                        for pid in list(by_profile.keys()) or [_XW_PROFILE]:
                            by_profile[pid] = plex_items
                except Exception as exc:
                    logger.warning("[Xadarr] Plex watchlist unavailable, leaving stored list: %s", exc)

            return jsonify(data), 200

        # ── PUT /settings ─────────────────────────────────────────────────────
        @bp.route("/settings", methods=["PUT"])
        def put_settings():
            """
            Save the full Xadarr settings blob.
            Xadarr calls this after any settings change or profile operation.
            """
            # Which devices may CHANGE the household's shared settings.
            #
            # Every Xadarr surface shares one settings blob, so any device that can write can
            # rewrite everyone's favourites, catalogues and server connections. A device that has
            # been switched off for a while comes back holding a stale copy and pushes it, which
            # is how a set of favourites was destroyed repeatedly in one evening — each time by a
            # different box that had simply been unplugged.
            #
            # Two lists live beside the settings blob, one IP per line:
            #   xadarr_allowed_ips.txt  — if present, ONLY these may write. Anything unknown,
            #                             including a box just plugged back in, is read-only
            #                             until it is vetted and added.
            #   xadarr_blocked_ips.txt  — always denied, even if allow-listed. For a device
            #                             belonging to someone else in the house.
            # Reads are never affected: a device that cannot write still works normally against
            # whatever the shared settings say.
            #
            # Matching is by IP, so any device on either list wants a DHCP reservation — a new
            # lease silently changes what it is allowed to do. Files rather than env vars so the
            # lists can change without recreating the container, which discards docker cp'd code.
            def _ip_list(filename):
                try:
                    with open(os.path.join(_DATA_DIR, filename)) as fh:
                        return {ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")}
                except OSError:
                    return None

            caller = request.remote_addr
            blocked = _ip_list("xadarr_blocked_ips.txt") or set()
            allowed = _ip_list("xadarr_allowed_ips.txt")
            denied = caller in blocked or (allowed is not None and caller not in allowed)
            if denied:
                logger.warning(
                    "Ignoring Xadarr settings PUT from read-only device %s "
                    "(add it to xadarr_allowed_ips.txt to let it write)", caller
                )
                return jsonify({"status": "ignored", "reason": "device is read-only"}), 200

            body = request.get_json(silent=True, force=True)
            if not body or not isinstance(body, dict):
                return jsonify({"error": "Expected a JSON object"}), 400

            # Plex owns the watchlist when Plex is configured, so a device does not get to write
            # it. The app still sends watchlistByProfile in its snapshot — it has no idea the
            # field is now derived — and accepting that would let a device with a stale copy
            # overwrite the list between refreshes. GET refills it from Plex either way, so this
            # only removes a window where the stored copy could disagree with Plex.
            if _xw_plex_configured():
                existing_wl = (_load_json(_SETTINGS_FILE, {}) or {}).get("watchlistByProfile")
                if existing_wl is not None:
                    body["watchlistByProfile"] = existing_wl
                else:
                    body.pop("watchlistByProfile", None)
            # Preserve homeServerConnectionJson if the incoming blob has blank tokens.
            # Prevents a device that lost its Keystore key from wiping credentials for all clients.
            existing = _load_json(_SETTINGS_FILE, {})
            existing_profiles = existing.get("profileSettingsById") or {}
            incoming_profiles = body.get("profileSettingsById") or {}
            for pid, existing_ps in existing_profiles.items():
                existing_conn = existing_ps.get("homeServerConnectionJson") if isinstance(existing_ps, dict) else None
                if not existing_conn:
                    continue
                incoming_ps = incoming_profiles.get(pid)
                if not isinstance(incoming_ps, dict):
                    continue
                incoming_conn = incoming_ps.get("homeServerConnectionJson")
                if not incoming_conn:
                    incoming_ps["homeServerConnectionJson"] = existing_conn
                else:
                    try:
                        conns = json.loads(incoming_conn).get("connections", [])
                        if conns and not any(c.get("accessToken") for c in conns):
                            incoming_ps["homeServerConnectionJson"] = existing_conn
                    except Exception:
                        pass
            # Preserve traktTokens per profile if the incoming blob omits a
            # profile's token. Trakt refresh tokens are single-use — whichever
            # device refreshes first rotates it, and any other device still
            # holding the old refresh token gets a 401 on its next refresh
            # attempt and clears its own local copy. Without this guard, that
            # device's very next settings push (for any unrelated change)
            # would wipe the still-valid, just-rotated token this server
            # already has, forcing every device to re-authenticate. Only a
            # profile the client explicitly disconnected (traktDisconnectedProfileIds)
            # is allowed to clear the stored token.
            existing_trakt_tokens = existing.get("traktTokens") or {}
            if existing_trakt_tokens:
                incoming_trakt_tokens = body.setdefault("traktTokens", {})
                disconnected_ids = set(body.get("traktDisconnectedProfileIds") or [])
                for pid, existing_token in existing_trakt_tokens.items():
                    if not isinstance(existing_token, dict) or not existing_token.get("accessToken"):
                        continue
                    if pid in disconnected_ids:
                        continue
                    incoming_token = incoming_trakt_tokens.get(pid)
                    if not isinstance(incoming_token, dict) or not incoming_token.get("accessToken"):
                        incoming_trakt_tokens[pid] = existing_token
            # Preserve neolink_username/neolink_password if the incoming blob omits them.
            # The TV app's Neolink URL field is a single string with no separate
            # username/password inputs — it only round-trips credentials it can
            # decompose out of that field, which are never set locally. Without this,
            # every settings push from a device wipes the credentials entered via the
            # web dashboard's separate URL/Username/Password rows within seconds.
            if not (body.get("neolink_username") or "").strip():
                existing_user = (existing.get("neolink_username") or "").strip()
                if existing_user:
                    body["neolink_username"] = existing_user
            if not (body.get("neolink_password") or "").strip():
                existing_pass = (existing.get("neolink_password") or "").strip()
                if existing_pass:
                    body["neolink_password"] = existing_pass
            # Preserve homeLayoutByProfile per profile if the incoming blob omits
            # it — an old (pre-home_layout) client's PUT is a full overwrite and
            # would otherwise silently wipe hero/footer config set from another device.
            existing_home_layout = existing.get("homeLayoutByProfile") or {}
            if existing_home_layout:
                incoming_home_layout = body.setdefault("homeLayoutByProfile", {})
                for pid, layout in existing_home_layout.items():
                    incoming_home_layout.setdefault(pid, layout)
            # Reject a favouriteChannels collapse rather than saving it. A client-side bug can
            # make a device honestly believe its own corrupted favourites are fresh local state —
            # it pushes with a legitimate, newer timestamp, and nothing upstream of this endpoint
            # can tell that apart from a real edit. That's exactly what destroyed a 13-channel
            # favourites list down to 7 (missing every local) not once but twice in one evening on
            # 2026-09-13, on two different devices, despite client-side fixes for the underlying
            # bug — each still had its own stale local copy at the moment it synced. Only guards a
            # *collapse*: a genuinely small list, or one that shrinks a little, is never blocked —
            # only losing more than half of a double-digit-or-larger list in one write.
            def _favorites_collapsed(existing_list, incoming_list):
                existing_list = existing_list or []
                incoming_list = incoming_list or []
                return len(existing_list) >= 4 and len(incoming_list) < len(existing_list) / 2

            existing_iptv_by_profile = existing.get("iptvByProfile") or {}
            incoming_iptv_by_profile = body.get("iptvByProfile") or {}
            for pid, existing_profile in existing_iptv_by_profile.items():
                if not isinstance(existing_profile, dict):
                    continue
                incoming_profile = incoming_iptv_by_profile.get(pid)
                if not isinstance(incoming_profile, dict):
                    continue
                if _favorites_collapsed(existing_profile.get("favoriteChannels"), incoming_profile.get("favoriteChannels")):
                    logger.warning(
                        "[Xadarr] Rejecting favoriteChannels collapse for profile %s from %s (%d -> %d) — keeping existing",
                        pid, caller,
                        len(existing_profile.get("favoriteChannels") or []),
                        len(incoming_profile.get("favoriteChannels") or []),
                    )
                    incoming_profile["favoriteChannels"] = existing_profile.get("favoriteChannels")
                    incoming_profile["favoriteChannelNames"] = existing_profile.get("favoriteChannelNames")
            if _favorites_collapsed(existing.get("iptvFavoriteChannels"), body.get("iptvFavoriteChannels")):
                logger.warning(
                    "[Xadarr] Rejecting root iptvFavoriteChannels collapse from %s (%d -> %d) — keeping existing",
                    caller,
                    len(existing.get("iptvFavoriteChannels") or []),
                    len(body.get("iptvFavoriteChannels") or []),
                )
                body["iptvFavoriteChannels"] = existing.get("iptvFavoriteChannels")
            # ── Newer wins, never older (Xadarr sync contract) ─────────────────────────────
            # Same rule the app enforces client-side (FavoritesSyncPolicy / pushToCloudLocked);
            # the server enforces it too so no single client bug can clobber newer state.
            #  1. Whole payload: an `updatedAt` older than the stored one is rejected (409, the
            #     client then pulls). Equal is fine: an unchanged device re-sends the stamp it
            #     pulled.
            #  2. Favourite channels carry their own `favoritesUpdatedAt` per profile, so an
            #     unrelated change can't drag a stale favourite list along: an older favourites
            #     stamp keeps the stored favourites while the rest of the write goes through.
            def _fav_count(blob):
                try:
                    pid_ = blob.get("activeProfileId") or "default"
                    prof = (blob.get("iptvByProfile") or {}).get(pid_) or {}
                    return len(prof.get("favoriteChannels") or [])
                except Exception:
                    return -1

            def _as_int(v):
                try:
                    return int(v or 0)
                except (TypeError, ValueError):
                    return 0

            existing_updated_at = _as_int(existing.get("updatedAt"))
            incoming_updated_at = _as_int(body.get("updatedAt"))
            if existing and incoming_updated_at < existing_updated_at:
                logger.warning(
                    "[Xadarr] Rejecting settings PUT from %s: older updatedAt %s < stored %s "
                    "(incoming favourites=%d, stored favourites=%d)",
                    caller, incoming_updated_at, existing_updated_at, _fav_count(body), _fav_count(existing),
                )
                return jsonify({
                    "status": "conflict",
                    "reason": "older updatedAt — pull the current settings and retry",
                    "serverUpdatedAt": existing_updated_at,
                    "serverVersion": int(existing.get("syncVersion") or 0),
                }), 409
            kept_favourites_for = []
            for pid, existing_profile in (existing.get("iptvByProfile") or {}).items():
                incoming_profile = (body.get("iptvByProfile") or {}).get(pid)
                if not isinstance(existing_profile, dict) or not isinstance(incoming_profile, dict):
                    continue
                if _as_int(incoming_profile.get("favoritesUpdatedAt")) < _as_int(existing_profile.get("favoritesUpdatedAt")):
                    for key in ("favoriteChannels", "favoriteChannelNames", "favoritesUpdatedAt"):
                        if key in existing_profile:
                            incoming_profile[key] = existing_profile.get(key)
                    kept_favourites_for.append(pid)
            if kept_favourites_for:
                active_pid = body.get("activeProfileId") or "default"
                if active_pid in kept_favourites_for:
                    body["iptvFavoriteChannels"] = ((body.get("iptvByProfile") or {}).get(active_pid) or {}).get("favoriteChannels")
                logger.warning(
                    "[Xadarr] Settings PUT from %s carried older favourites for %s — kept stored favourites",
                    caller, ",".join(kept_favourites_for),
                )

            # Version check, not a timestamp check. A device proves it isn't stale by having
            # actually seen the current server state -- not by claiming a newer clock. Only
            # devices sending a syncVersion (any build with this change) are gated; a build
            # that predates it sends none and falls through to the old, clock-based behavior
            # on the client side, so a mixed fleet degrades gracefully while every device
            # updates. Joe, 2026-09-27, after a clock-skewed device kept clobbering a freshly
            # curated hiddenGroups list despite two prior client-side fixes: "I've been
            # consistent that not[hing] should push there[sic] settings unless it's the
            # newest yet[...] every device I move to clobbers the settings."
            incoming_version = body.get("syncVersion")
            if incoming_version is not None:
                current_version = int(existing.get("syncVersion") or 0)
                try:
                    incoming_version = int(incoming_version)
                except (TypeError, ValueError):
                    incoming_version = None
                if incoming_version is not None and incoming_version != current_version:
                    logger.warning(
                        "[Xadarr] Rejecting settings PUT from %s: stale syncVersion %s != current %s",
                        caller, incoming_version, current_version,
                    )
                    return jsonify({
                        "status": "conflict",
                        "reason": "stale syncVersion — pull the current settings and retry",
                        "serverVersion": current_version,
                    }), 409

            _hidden_before = _hidden_groups_signature(existing)
            ok = _save_settings(body)
            if not ok:
                return jsonify({"error": "Failed to write settings"}), 500
            if _hidden_groups_signature(body) != _hidden_before:
                # Inline, not in a thread: a TV that just unhid a group refetches the guide
                # profile's EPG as soon as this returns and must see the group's listings.
                try:
                    from integrations.dispatcharr import sync_xadarr_guide_profile
                    sync_xadarr_guide_profile("hidden groups changed")
                except Exception as _exc:
                    logger.warning(f"[Xadarr] guide profile sync skipped: {_exc}")
            profiles = len(body.get("profiles") or [])
            logger.info(
                "[Xadarr] Settings saved from %s — %d profile(s), updatedAt %s, favourites=%d, syncVersion now %s",
                caller, profiles, incoming_updated_at, _fav_count(body), body.get("syncVersion"),
            )
            return jsonify({"status": "saved", "profiles": profiles}), 200

        # ── POST /webhook ─────────────────────────────────────────────────────
        @bp.route("/webhook", methods=["POST"])
        def webhook():
            data = request.get_json(silent=True) or {}
            event      = data.get("event", "unknown")
            title      = data.get("title", "Unknown")
            tmdb_id    = data.get("tmdb_id")
            media_type = data.get("media_type", "?")
            progress   = float(data.get("progress_percent") or 0)
            season     = data.get("season")
            episode    = data.get("episode")

            ep_info = f" S{season:02d}E{episode:02d}" if season and episode else ""
            logger.info(
                f"[Xadarr] {event.upper()} — {title}{ep_info} "
                f"({media_type} tmdb={tmdb_id}) {progress}%"
            )

            # Log to history file
            entry = {
                "timestamp":    datetime.now(timezone.utc).isoformat(),
                "event":        event,
                "title":        title,
                "episodeTitle": data.get("episodeTitle", ep_info.strip()),
                "mediaType":    media_type,
                "tmdbId":       tmdb_id,
                "positionMs":   data.get("positionMs") or int((data.get("position_seconds") or 0) * 1000),
                "durationMs":   data.get("durationMs") or int((data.get("duration_seconds") or 0) * 1000),
                "streamUrl":    data.get("streamUrl", ""),
            }
            with _LOCK:
                history = _load_json(_HISTORY_FILE, [])
                history.insert(0, entry)
                _save_json(_HISTORY_FILE, history[:500])

            # Update live player state + broadcast to SSE clients
            global _player_state
            if event in ("start", "progress"):
                _player_state = {
                    "isPlaying":    True,
                    "isPaused":     False,
                    "title":        title,
                    "episodeTitle": entry["episodeTitle"],
                    "overview":     data.get("overview", ""),
                    "positionMs":   entry["positionMs"],
                    "durationMs":   entry["durationMs"],
                    "streamUrl":    entry["streamUrl"],
                    "isLive":       data.get("isLive", False),
                }
            elif event == "pause":
                _player_state = {**_player_state, "isPlaying": False, "isPaused": True}
            elif event in ("stop", "finish"):
                _player_state = {**_player_state, "isPlaying": False, "isPaused": False}
            _broadcast_player_state()

            # ── Rule processing ───────────────────────────────────────────────
            # Only TV episodes with a known TMDB ID trigger Sonarr rule processing.
            # Movies and live IPTV streams are skipped.
            is_tv = media_type in ("tv", "show", "series", "episode") and bool(season) and bool(episode)
            if is_tv and tmdb_id and not data.get("isLive"):
                ep_key = f"{tmdb_id}:{season}:{episode}"

                if event == "start":
                    # New watch session — reset dedup so this episode can be processed again
                    with _processed_lock:
                        data = _processed_episodes_load()
                        if data.pop(ep_key, None) is not None:
                            _processed_episodes_save(data)
                    logger.debug(f"[Xadarr] Reset dedup for {ep_key}")

                elif event in ("progress", "stop", "finish"):
                    threshold = _get_completion_threshold()
                    logger.debug(
                        f"[Xadarr] {event.upper()} {ep_key} at {progress}% "
                        f"(threshold={threshold}%)"
                    )
                    if progress >= threshold:
                        # Check-and-mark atomically under the lock, *before* triggering —
                        # not after — so a second worker landing here (even moments
                        # later, while _trigger_rule_processing's subprocess call is
                        # still running) sees the mark and skips instead of racing in.
                        with _processed_lock:
                            data = _processed_episodes_load()
                            already_processed = ep_key in data
                            if not already_processed:
                                data[ep_key] = time.time()
                                _processed_episodes_save(data)

                        # A just-finished episode moves that show's NOW slot -- don't serve
                        # the guide (or Details, which reads the same answer) a stale one.
                        _guide_schedule_cache["data"] = None
                        _movie_guide_cache["data"] = None
                        if already_processed:
                            logger.debug(f"[Xadarr] {ep_key} already processed this session — skipping")
                        else:
                            logger.info(
                                f"[Xadarr] Threshold reached for {title}{ep_info} "
                                f"({progress}% >= {threshold}%) — triggering rule processing"
                            )
                            _trigger_rule_processing(
                                title=title,
                                tmdb_id=str(tmdb_id),
                                season=season,
                                episode=episode,
                            )
                    else:
                        logger.debug(
                            f"[Xadarr] Below threshold ({progress}% < {threshold}%) — not processing"
                        )

            return jsonify({"status": "received"}), 200

        # ── Compat: old /api/integration/arvio/* URLs ────────────────────────
        arvio_bp = Blueprint("arvio_compat", __name__, url_prefix="/api/integration/arvio")

        @arvio_bp.route("/webhook", methods=["POST"])
        def arvio_webhook_compat():
            return webhook()

        @arvio_bp.route("/status", methods=["GET"])
        def arvio_status_compat():
            return status()

        @arvio_bp.route("/settings", methods=["GET", "PUT"])
        def arvio_settings_compat():
            return settings() if request.method == "GET" else save_settings()

        # ── GET /settings/backup ─────────────────────────────────────────────
        @bp.route("/settings/backup", methods=["GET"])
        def download_settings_backup():
            """
            Download the current settings blob as a JSON file.
            Mirrors xadarr-server's GET /api/integration/xadarr/settings/backup.
            """
            from flask import make_response
            data = _load_settings()
            if data is None:
                return jsonify({"error": "No settings saved yet"}), 404
            payload = json.dumps(data, ensure_ascii=False, indent=2)
            resp = make_response(payload, 200)
            resp.headers["Content-Type"] = "application/json"
            resp.headers["Content-Disposition"] = "attachment; filename=xadarr_settings_backup.json"
            return resp

        # ── POST /settings/backup ─────────────────────────────────────────────
        @bp.route("/settings/backup", methods=["POST"])
        def upload_settings_backup():
            """
            Restore settings from a JSON file upload or raw JSON body.
            Mirrors xadarr-server's POST /api/integration/xadarr/settings/backup.
            """
            # Accept either multipart file upload or raw JSON body
            data = None
            if request.files.get("file"):
                try:
                    data = json.load(request.files["file"])
                except Exception as exc:
                    return jsonify({"error": f"Invalid JSON file: {exc}"}), 400
            else:
                data = request.get_json(silent=True, force=True)

            if not data or not isinstance(data, dict):
                return jsonify({"error": "Expected a JSON object"}), 400
            ok = _save_settings(data)
            if not ok:
                return jsonify({"error": "Failed to write settings"}), 500
            profiles = len(data.get("profiles") or [])
            logger.info(f"[Xadarr] Settings restored from backup — {profiles} profile(s)")
            return jsonify({"status": "restored", "profiles": profiles}), 200

        # ── GET/DELETE /history ───────────────────────────────────────────────
        @bp.route("/history", methods=["GET"])
        def get_history():
            limit = int(request.args.get("limit", 200))
            return jsonify(_load_json(_HISTORY_FILE, [])[:limit])

        @bp.route("/history", methods=["DELETE"])
        def clear_history():
            _save_json(_HISTORY_FILE, [])
            return jsonify({"ok": True})

        # ── Player state + SSE ────────────────────────────────────────────────
        @bp.route("/dashboard/player/state", methods=["GET"])
        def dashboard_player_state():
            return jsonify(_player_state)

        @bp.route("/dashboard/player/events", methods=["GET"])
        def dashboard_player_events():
            q: queue.Queue = queue.Queue(maxsize=10)
            with _sse_lock:
                _sse_queues.append(q)

            def generate():
                yield "data: " + json.dumps(_player_state) + "\n\n"
                try:
                    while True:
                        try:
                            yield q.get(timeout=30)
                        except queue.Empty:
                            yield ": keepalive\n\n"
                except GeneratorExit:
                    pass
                finally:
                    with _sse_lock:
                        if q in _sse_queues:
                            _sse_queues.remove(q)

            return Response(
                stream_with_context(generate()),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        # ── UI blueprint (served at /xadarr) ───────────────────────────────────
        ui_bp = Blueprint("xadarr_ui", __name__, url_prefix="/xadarr")

        @ui_bp.route("/")
        @ui_bp.route("/home")
        def xadarr_embed_home():
            return render_template("xadarr_embed.html", section="home")

        @ui_bp.route("/discover")
        def xadarr_embed_discover():
            return render_template("xadarr_embed.html", section="discover")

        @ui_bp.route("/search")
        def xadarr_embed_search():
            return render_template("xadarr_embed.html", section="search")

        @ui_bp.route("/cameras")
        def xadarr_embed_cameras():
            return render_template("xadarr_embed.html", section="cameras")

        @ui_bp.route("/settings")
        def xadarr_embed_settings():
            return render_template("xadarr_embed.html", section="settings")

        @ui_bp.route("/webhook", methods=["POST"])
        def xadarr_short_webhook():
            return webhook()

        @ui_bp.route("/<path:path>")
        def serve_ui(path):
            if os.path.exists(os.path.join(_STATIC_DIR, path)):
                return send_from_directory(_STATIC_DIR, path)
            return redirect("/xadarr/home")

        # ── Addon manifest blueprint ────────────────────────────────────────────
        # Hosted at /api/addon/xadarr-bridge/manifest.json so the Xadarr app's
        # addon manager can install it via:
        #   http://192.168.254.205:5002/api/addon/xadarr-bridge
        # The xadarr.episeerrSync.syncPrefix field tells CloudSyncRepository which
        # API prefix to use, enabling Episeerr to serve as the sync backend.
        addon_bp = Blueprint("xadarr_addon", __name__, url_prefix="/api/addon/xadarr-bridge")

        @addon_bp.route("/manifest.json", methods=["GET"])
        def addon_manifest():
            host = request.host_url.rstrip("/")
            return jsonify({
                "id":          "episeerr.sync.bridge",
                "name":        "Episeerr Sync Bridge",
                "version":     "1.0.0",
                "description": "Routes Xadarr settings sync and webhooks to this Episeerr instance",
                "logo":        f"{host}/static/logo.png",
                "types":       [],
                "resources":   [],
                "catalogs":    [],
                "xadarr": {
                    "extensions":   ["episeerr_sync"],
                    "episeerr_sync": {
                        "syncPrefix": "/api/integration/xadarr",
                    },
                },
            }), 200

        # ── Dispatcharr bridge addon manifest ──────────────────────────────────
        # Replaces http://<xadarr-server>:7979/dispatcharr-bridge/manifest.json.
        # Install in Xadarr app from: http://<episeerr>:5002/api/addon/dispatcharr-bridge
        dc_bp = Blueprint("dispatcharr_addon", __name__, url_prefix="/api/addon/dispatcharr-bridge")

        @dc_bp.route("/manifest.json", methods=["GET"])
        def dispatcharr_manifest():
            return jsonify({
                "id":          "com.joe.dispatcharr-bridge",
                "version":     "1.0.0",
                "name":        "Dispatcharr Bridge",
                "description": "Dispatcharr integration for IPTV group management",
                "catalogs":    [],
                "resources":   [],
                "xadarr": {
                    "extensions":    ["group_blacklist"],
                    "groupBlacklist": {
                        "defaultPath": "/data/dispatcharr_blacklist.txt",
                    },
                },
            }), 200

        # ── Web UI API blueprint (mirrors xadarr-server API at /xadarr/api) ──────
        web_bp = Blueprint("xadarr_web", __name__, url_prefix="/xadarr/api")

        # ── Settings ─────────────────────────────────────────────────────────
        @web_bp.route("/settings", methods=["GET"])
        def web_get_settings():
            blob = _load_json(_SETTINGS_FILE, {})
            for k, v in _XW_WEBHOOK_DEFAULTS.items():
                blob.setdefault(k, v)
            return jsonify(blob)

        @web_bp.route("/settings", methods=["POST"])
        def web_post_settings():
            data = request.get_json(force=True) or {}
            existing = _load_json(_SETTINGS_FILE, {})
            existing.update(data)
            _save_json(_SETTINGS_FILE, existing)
            return jsonify({"ok": True})

        # ── Setup: servers ────────────────────────────────────────────────────
        @web_bp.route("/setup/servers", methods=["GET"])
        def web_get_servers():
            blob = _xw_blob()
            servers = _xw_connections(blob)
            safe = [{k: v for k, v in s.items() if k not in ("accessToken", "accountToken")}
                    for s in servers]
            return jsonify(safe)

        @web_bp.route("/setup/servers/connect", methods=["POST"])
        def web_connect_server():
            body = request.get_json(force=True) or {}
            kind = body.get("kind", "").upper()
            server_url = body.get("url", "").rstrip("/")
            display_name = body.get("displayName", "")
            if not server_url:
                return jsonify({"error": "url required"}), 400
            try:
                if kind in ("JELLYFIN", "EMBY", ""):
                    username = body.get("username", "")
                    password = body.get("password", "")
                    if not kind:
                        kind = _xw_detect_server(server_url)
                    if kind == "UNKNOWN":
                        return jsonify({"error": "Could not detect server type — specify kind"}), 400
                    auth = _xw_auth_jf_emby(server_url, username, password)
                    conn = {
                        "enabled": True,
                        "connectionId": f"{kind}:{server_url}:{auth['userId']}",
                        "serverUrl": server_url,
                        "displayName": display_name or auth["serverName"] or server_url,
                        "serverName": auth["serverName"],
                        "serverKind": kind,
                        "serverId": auth["serverId"],
                        "userId": auth["userId"],
                        "userName": auth["userName"],
                        "accessToken": auth["accessToken"],
                        "accountToken": "",
                        "collections": [],
                        "lastConnectedAt": int(datetime.now(timezone.utc).timestamp() * 1000),
                    }
                elif kind == "PLEX":
                    token = body.get("token", "")
                    if not token:
                        return jsonify({"error": "token required for Plex"}), 400
                    info = _xw_test_plex(server_url, token)
                    conn = {
                        "enabled": True,
                        "connectionId": f"PLEX:{server_url}",
                        "serverUrl": server_url,
                        "displayName": display_name or info["serverName"] or server_url,
                        "serverName": info["serverName"],
                        "serverKind": "PLEX",
                        "serverId": info["serverId"],
                        "userId": "", "userName": "",
                        "accessToken": token, "accountToken": token,
                        "collections": info.get("collections") or [],
                        "lastConnectedAt": int(datetime.now(timezone.utc).timestamp() * 1000),
                    }
                else:
                    return jsonify({"error": f"Unknown kind: {kind}"}), 400

                blob = _xw_blob()
                conns = [c for c in _xw_connections(blob) if c.get("connectionId") != conn["connectionId"]]
                conns.append(conn)
                _xw_set_connections(blob, conns)
                _xw_save_blob(blob)
                safe = {k: v for k, v in conn.items() if k not in ("accessToken", "accountToken")}
                return jsonify({"ok": True, "connection": safe})
            except Exception as exc:
                msg = str(exc)
                if "401" in msg:
                    return jsonify({"error": "Authentication failed — wrong username or password"}), 400
                return jsonify({"error": msg}), 500

        @web_bp.route("/setup/servers/<connection_id>", methods=["PATCH"])
        def web_rename_server(connection_id):
            body = request.get_json(force=True) or {}
            blob = _xw_blob()
            conns = _xw_connections(blob)
            for c in conns:
                if c.get("connectionId") == connection_id:
                    c["displayName"] = body.get("displayName", "").strip()
                    break
            _xw_set_connections(blob, conns)
            _xw_save_blob(blob)
            return jsonify({"ok": True})

        @web_bp.route("/setup/servers/<connection_id>", methods=["DELETE"])
        def web_delete_server(connection_id):
            blob = _xw_blob()
            conns = [c for c in _xw_connections(blob) if c.get("connectionId") != connection_id]
            _xw_set_connections(blob, conns)
            _xw_save_blob(blob)
            return jsonify({"ok": True})

        # ── Setup: IPTV ───────────────────────────────────────────────────────
        @web_bp.route("/setup/iptv", methods=["GET"])
        def web_get_iptv():
            return jsonify(_xw_iptv(_xw_blob()))

        @web_bp.route("/setup/iptv", methods=["POST"])
        def web_save_iptv():
            body = request.get_json(force=True) or {}
            blob = _xw_blob()
            _xw_set_iptv(blob, body.get("m3uUrl", ""), body.get("epgUrl", ""))
            _xw_save_blob(blob)
            return jsonify({"ok": True})

        # ── Setup: addons ─────────────────────────────────────────────────────
        @web_bp.route("/setup/addons", methods=["GET"])
        def web_get_addons():
            return jsonify(_xw_addons(_xw_blob()))

        @web_bp.route("/setup/addons", methods=["POST"])
        def web_add_addon():
            body = request.get_json(force=True) or {}
            manifest_url = body.get("url", "").strip().rstrip("/")
            if not manifest_url:
                return jsonify({"error": "url required"}), 400
            fetch_url = manifest_url if manifest_url.endswith("manifest.json") else manifest_url + "/manifest.json"
            try:
                r = _http.get(fetch_url, timeout=10)
                r.raise_for_status()
                manifest = r.json()
            except Exception as exc:
                return jsonify({"error": f"Could not fetch manifest: {exc}"}), 400
            addon = {
                "id": manifest.get("id", manifest_url),
                "name": manifest.get("name", "Unknown"),
                "version": manifest.get("version", "0.0.1"),
                "description": manifest.get("description", ""),
                "isInstalled": True, "isEnabled": True,
                "type": "COMMUNITY", "runtimeKind": "STREMIO",
                "installSource": "DIRECT_URL",
                "url": manifest_url, "logo": manifest.get("logo"),
                "transportUrl": manifest_url,
            }
            blob = _xw_blob()
            addons = [a for a in _xw_addons(blob) if a.get("id") != addon["id"]]
            addons.append(addon)
            _xw_set_addons(blob, addons)
            _xw_save_blob(blob)
            return jsonify({"ok": True, "addon": addon})

        @web_bp.route("/setup/addons/<path:addon_id>", methods=["DELETE"])
        def web_delete_addon(addon_id):
            blob = _xw_blob()
            _xw_set_addons(blob, [a for a in _xw_addons(blob) if a.get("id") != addon_id])
            _xw_save_blob(blob)
            return jsonify({"ok": True})

        # ── Catalogues ────────────────────────────────────────────────────────
        @web_bp.route("/catalogues", methods=["GET"])
        def web_get_catalogues():
            blob = _xw_blob()
            cats = _xw_catalogues(blob)
            visibility = _xw_row_visibility()
            synthetic = []
            for i, sc in enumerate(_XW_SYNTHETIC_CATS):
                hidden = visibility.get(sc["id"], False)
                sort_order = visibility.get(f"{sc['id']}_sort", i - len(_XW_SYNTHETIC_CATS))
                synthetic.append({**sc, "isHidden": hidden,
                                   "placement": "HIDDEN" if hidden else "HOME",
                                   "sortOrder": sort_order})
            for i, c in enumerate(cats):
                if c.get("sortOrder") is None:
                    c["sortOrder"] = i
            merged = synthetic + cats
            merged.sort(key=lambda c: (c.get("sortOrder") or 0))
            return jsonify(merged)

        @web_bp.route("/catalogues", methods=["PUT"])
        def web_put_catalogues():
            cats = request.get_json(force=True) or []
            synthetic = [c for c in cats if c.get("id") in _XW_SYNTHETIC_IDS]
            real = [c for c in cats if c.get("id") not in _XW_SYNTHETIC_IDS]
            if synthetic:
                v = _xw_row_visibility()
                for sc in synthetic:
                    v[sc["id"]] = sc.get("placement") == "HIDDEN" or bool(sc.get("isHidden"))
                    v[f"{sc['id']}_sort"] = sc.get("sortOrder", 0)
                _xw_save_row_visibility(v)
            blob = _xw_blob()
            _xw_set_catalogues(blob, real)
            _xw_save_blob(blob)
            return jsonify({"ok": True})

        # ── Trakt ─────────────────────────────────────────────────────────────
        @web_bp.route("/trakt/status", methods=["GET"])
        def web_trakt_status():
            blob = _xw_blob()
            tokens = (blob.get("traktTokens") or {}).get(_XW_PROFILE, {})
            client_id = blob.get("trakt_client_id", "")
            connected = bool(tokens.get("accessToken"))
            return jsonify({
                "connected": connected,
                "hasClientId": bool(client_id),
                "clientIdHint": (client_id[:6] + "…") if client_id else "",
            })

        @web_bp.route("/trakt/connect", methods=["GET"])
        def web_trakt_connect():
            blob = _xw_blob()
            client_id = blob.get("trakt_client_id", "")
            if not client_id:
                return "No Trakt Client ID configured — add it in Settings first", 400
            redirect_uri = request.host_url.rstrip("/") + "/xadarr/api/trakt/callback"
            auth_url = (
                "https://trakt.tv/oauth/authorize"
                f"?response_type=code&client_id={client_id}&redirect_uri={redirect_uri}"
            )
            return redirect(auth_url)

        @web_bp.route("/trakt/callback", methods=["GET"])
        def web_trakt_callback():
            code = request.args.get("code", "")
            if not code:
                return "No code received from Trakt", 400
            blob = _xw_blob()
            client_id = blob.get("trakt_client_id", "")
            client_secret = blob.get("trakt_client_secret", "")
            redirect_uri = request.host_url.rstrip("/") + "/xadarr/api/trakt/callback"
            try:
                r = _http.post(
                    "https://api.trakt.tv/oauth/token",
                    json={
                        "code": code, "client_id": client_id, "client_secret": client_secret,
                        "redirect_uri": redirect_uri, "grant_type": "authorization_code",
                    },
                    headers={"Content-Type": "application/json"},
                    timeout=15,
                )
                r.raise_for_status()
                tok = r.json()
                import time as _time
                blob.setdefault("traktTokens", {})[_XW_PROFILE] = {
                    "accessToken": tok.get("access_token"),
                    "refreshToken": tok.get("refresh_token"),
                    "expiresAt": int(_time.time() * 1000) + tok.get("expires_in", 0) * 1000,
                }
                blob["traktLinked"] = True
                _xw_save_blob(blob)
                return redirect("/xadarr?trakt=connected")
            except Exception as exc:
                return f"Trakt token exchange failed: {exc}", 502

        @web_bp.route("/trakt/disconnect", methods=["POST"])
        def web_trakt_disconnect():
            blob = _xw_blob()
            blob.setdefault("traktTokens", {})[_XW_PROFILE] = {}
            blob["traktLinked"] = False
            _xw_save_blob(blob)
            return jsonify({"ok": True})

        # ── Watchlist ─────────────────────────────────────────────────────────
        @web_bp.route("/media/watchlist", methods=["GET"])
        def web_get_watchlist():
            # Plex is preferred whenever it's configured — Trakt remains the
            # fallback for setups without Plex (Joe, 2026-07-31: keep Trakt
            # available, don't remove it globally).
            if _xw_plex_configured():
                items = _xw_fetch_plex_watchlist_items()
            else:
                blob = _xw_blob()
                _xw_flush_trakt_outbox(blob)
                items = _xw_reconcile_watchlist_with_trakt(blob)
            return jsonify(_xw_watchlist_to_web(items))

        @web_bp.route("/media/watchlist", methods=["POST"])
        def web_add_watchlist():
            item = request.get_json(force=True) or {}
            tmdb_id = item.get("id") or item.get("tmdbId")
            if not tmdb_id:
                return jsonify({"error": "missing id"}), 400
            tmdb_id = int(tmdb_id)
            media_type = _xw_norm_media(item.get("mediaType") or "movie")
            poster_path = item.get("posterPath") or item.get("image") or ""
            backdrop_path = item.get("backdropPath") or item.get("backdropUrl") or ""
            title = item.get("title", "")
            if not poster_path:
                endpoint = "/movie/" if media_type == "movie" else "/tv/"
                tmdb_data = _xw_tmdb(endpoint + str(tmdb_id))
                if tmdb_data:
                    if tmdb_data.get("poster_path"):
                        poster_path = "https://image.tmdb.org/t/p/w342" + tmdb_data["poster_path"]
                    if tmdb_data.get("backdrop_path"):
                        backdrop_path = "https://image.tmdb.org/t/p/w780" + tmdb_data["backdrop_path"]
                    if not title:
                        title = tmdb_data.get("title") or tmdb_data.get("name") or ""
            blob = _xw_blob()
            wl = _xw_watchlist(blob)
            if not any(int(w.get("tmdbId") or w.get("id") or 0) == tmdb_id for w in wl):
                import time as _time
                new_item = {
                    "tmdbId": tmdb_id, "title": title, "mediaType": media_type,
                    "posterPath": poster_path, "backdropPath": backdrop_path,
                    "addedAt": int(_time.time() * 1000), "sourceOrder": 0,
                }
                wl.insert(0, new_item)
                _xw_set_watchlist(blob, wl)
                _xw_save_blob(blob)
                if _xw_plex_configured():
                    ok, detail = _xw_add_to_plex_watchlist(tmdb_id, media_type, title)
                    if not ok:
                        return jsonify({"ok": True, "warning": f"not added to Plex watchlist: {detail}"})
                else:
                    _xw_trakt_watchlist_push(blob, tmdb_id, media_type, add=True)
            return jsonify({"ok": True})

        @web_bp.route("/media/watchlist/<media_type>/<int:item_id>", methods=["DELETE"])
        def web_delete_watchlist(media_type, item_id):
            blob = _xw_blob()
            wl = [w for w in _xw_watchlist(blob) if int(w.get("tmdbId") or w.get("id") or 0) != item_id]
            _xw_set_watchlist(blob, wl)
            _xw_trakt_watchlist_push(blob, item_id, _xw_norm_media(media_type), add=False)
            _xw_save_blob(blob)
            threading.Thread(target=_xw_remove_from_plex_watchlist,
                             args=(item_id, media_type), daemon=True).start()
            return jsonify({"ok": True})

        # ── Continue watching ─────────────────────────────────────────────────
        @web_bp.route("/media/continue-watching", methods=["GET"])
        def web_continue_watching():
            blob = _xw_blob()
            pid = _xw_pid(blob)
            items = blob.get("localContinueWatchingByProfile", {}).get(pid, [])
            result = [{
                "id": it.get("id"), "title": it.get("title", ""),
                "episode": it.get("episode"), "episodeTitle": it.get("episodeTitle", ""),
                "season": it.get("season"), "mediaType": it.get("mediaType", ""),
                "image": it.get("posterPath", ""), "backdropUrl": it.get("backdropPath", ""),
                "progress": it.get("progress", 0), "durationSeconds": it.get("durationSeconds", 0),
                "resumePositionSeconds": it.get("resumePositionSeconds", 0),
            } for it in items]
            return jsonify(result)

        # ── History ───────────────────────────────────────────────────────────
        @web_bp.route("/media/history", methods=["GET"])
        def web_get_history():
            limit = int(request.args.get("limit", 50))
            return jsonify(_load_json(_HISTORY_FILE, [])[:limit])

        @web_bp.route("/media/history", methods=["DELETE"])
        def web_clear_history():
            _save_json(_HISTORY_FILE, [])
            return jsonify({"ok": True})

        # ── TMDB: detail / search / discover / trending / popular / upcoming ──
        @web_bp.route("/media/detail", methods=["GET"])
        def web_media_detail():
            tmdb_id = request.args.get("id", "").strip()
            media_type = request.args.get("type", "movie").strip()
            if not tmdb_id:
                return jsonify({"error": "id required"}), 400
            endpoint = f"/tv/{tmdb_id}" if media_type == "tv" else f"/movie/{tmdb_id}"
            data = _xw_tmdb(endpoint, {"append_to_response": "credits"})
            if not data:
                return jsonify({"error": "not found"}), 404
            item = _xw_map_tmdb(data, media_type)
            item["genres"] = [g["name"] for g in data.get("genres", [])]
            item["runtime"] = data.get("runtime") or (data.get("episode_run_time") or [None])[0]
            item["tagline"] = data.get("tagline", "")
            item["status"] = data.get("status", "")
            item["cast"] = [c["name"] for c in data.get("credits", {}).get("cast", [])[:6]]
            return jsonify(_xw_mark_watchlist([item])[0])

        @web_bp.route("/media/search", methods=["GET"])
        def web_media_search():
            q = request.args.get("q", "").strip()
            if len(q) < 2:
                return jsonify([])
            data = _xw_tmdb("/search/multi", {"query": q, "page": 1})
            if not data:
                return jsonify({"error": "TMDB not configured"}), 503
            items = [_xw_map_tmdb(r) for r in data.get("results", [])
                     if r.get("media_type") in ("movie", "tv") and r.get("poster_path")]
            return jsonify(_xw_mark_watchlist(items))

        @web_bp.route("/media/discover", methods=["GET"])
        def web_media_discover():
            provider_id = request.args.get("provider_id", "").strip()
            genre_id    = request.args.get("genre_id",    "").strip()
            year_start  = request.args.get("year_start",  "").strip()
            year_end    = request.args.get("year_end",    "").strip()
            franchise   = request.args.get("franchise",   "").strip().lower()
            if not provider_id and not genre_id and not year_start and not franchise:
                return jsonify({"movies": [], "shows": []})
            if franchise:
                kw_id = _XW_FRANCHISE_KW.get(franchise)
                if not kw_id:
                    return jsonify({"movies": [], "shows": []})
                data = _xw_tmdb("/discover/movie", {"with_keywords": kw_id, "sort_by": "popularity.desc", "page": 1}) or {}
                movies = [_xw_map_tmdb(r, "movie") for r in data.get("results", []) if r.get("poster_path")][:20]
                return jsonify({"movies": _xw_mark_watchlist(movies), "shows": []})
            tv_genre_map = {"28": "10759", "14": "10765", "878": "10765", "10752": "10768"}
            base_m = {"sort_by": "popularity.desc", "vote_count.gte": 20}
            base_t = {"sort_by": "popularity.desc", "vote_count.gte": 20}
            if provider_id:
                base_m.update({"with_watch_providers": provider_id, "watch_region": "US"})
                base_t.update({"with_watch_providers": provider_id, "watch_region": "US"})
            if genre_id:
                base_m["with_genres"] = genre_id
                base_t["with_genres"] = tv_genre_map.get(genre_id, genre_id)
            if year_start and year_end:
                base_m.update({"primary_release_date.gte": f"{year_start}-01-01", "primary_release_date.lte": f"{year_end}-12-31"})
                base_t.update({"first_air_date.gte": f"{year_start}-01-01", "first_air_date.lte": f"{year_end}-12-31"})
            def _pages(endpoint, params, pages=3):
                seen, results = set(), []
                for p in range(1, pages + 1):
                    data = _xw_tmdb(endpoint, {**params, "page": p}) or {}
                    for r in data.get("results", []):
                        if r.get("poster_path") and r["id"] not in seen:
                            seen.add(r["id"]); results.append(r)
                    if p >= (data.get("total_pages") or 1):
                        break
                return results
            movies = [_xw_map_tmdb(r, "movie") for r in _pages("/discover/movie", base_m)]
            shows  = [_xw_map_tmdb(r, "tv")    for r in _pages("/discover/tv",    base_t)]
            return jsonify({"movies": _xw_mark_watchlist(movies), "shows": _xw_mark_watchlist(shows)})

        @web_bp.route("/media/search-discover", methods=["GET"])
        def web_search_discover():
            from datetime import timedelta
            type_filter = request.args.get("type", "all").strip()
            genre_id    = request.args.get("genre_id", "").strip()
            today            = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            one_year_ago     = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d")
            three_months_ago = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
            tv_genre_map = {"28": "10759", "14": "10765", "878": "10765", "10752": "10768"}
            movie_genre = genre_id or None
            tv_genre    = tv_genre_map.get(genre_id, genre_id) if genre_id else None

            def _fetch(endpoint, sort_by, extra):
                data = _xw_tmdb(endpoint, {"sort_by": sort_by, "page": 1, **extra}) or {}
                return [r for r in data.get("results", []) if r.get("poster_path")][:20]

            def fm(sort_by, extra):
                return _fetch("/discover/movie", sort_by, {**extra, **({"with_genres": movie_genre} if movie_genre else {})})

            def ft(sort_by, extra):
                return _fetch("/discover/tv", sort_by, {**extra, **({"with_genres": tv_genre} if tv_genre else {})})

            def build(sort_by, m_extra, t_extra):
                if type_filter == "movies":
                    return [_xw_map_tmdb(r, "movie") for r in fm(sort_by, m_extra)]
                if type_filter == "tv":
                    return [_xw_map_tmdb(r, "tv") for r in ft(sort_by, t_extra)]
                m = [_xw_map_tmdb(r, "movie") for r in fm(sort_by, m_extra)]
                t = [_xw_map_tmdb(r, "tv")    for r in ft(sort_by, t_extra)]
                out = []
                for i in range(max(len(m), len(t))):
                    if i < len(m): out.append(m[i])
                    if i < len(t): out.append(t[i])
                return out[:20]

            result = {
                "trending":          build("popularity.desc",  {"vote_count.gte": 50,   "primary_release_date.lte": today}, {"vote_count.gte": 50,   "first_air_date.lte": today}),
                "popular_this_year": build("popularity.desc",  {"vote_count.gte": 20,   "primary_release_date.gte": one_year_ago, "primary_release_date.lte": today}, {"vote_count.gte": 20, "first_air_date.gte": one_year_ago, "first_air_date.lte": today}),
                "top_rated":         build("vote_average.desc",{"vote_count.gte": 1000, "primary_release_date.lte": today}, {"vote_count.gte": 1000, "first_air_date.lte": today}),
                "new_releases":      build("popularity.desc",  {"vote_count.gte": 10,   "primary_release_date.gte": three_months_ago, "primary_release_date.lte": today}, {"vote_count.gte": 10, "first_air_date.gte": three_months_ago, "first_air_date.lte": today}),
                "hidden_gems":       build("vote_average.desc",{"vote_count.gte": 200,  "vote_count.lte": 5000, "primary_release_date.lte": today}, {"vote_count.gte": 200, "vote_count.lte": 5000, "first_air_date.lte": today}),
            }
            for arr in result.values():
                _xw_mark_watchlist(arr)
            return jsonify(result)

        @web_bp.route("/media/trending", methods=["GET"])
        def web_media_trending():
            movies = _xw_tmdb("/trending/movie/week") or {}
            shows  = _xw_tmdb("/trending/tv/week")    or {}
            items = (
                [_xw_map_tmdb(r, "movie") for r in movies.get("results", []) if r.get("poster_path")]
                + [_xw_map_tmdb(r, "tv") for r in shows.get("results", []) if r.get("poster_path")]
            )
            items.sort(key=lambda x: x["popularity"], reverse=True)
            return jsonify(_xw_mark_watchlist(items[:40]))

        @web_bp.route("/media/popular", methods=["GET"])
        def web_media_popular():
            movies = _xw_tmdb("/movie/popular") or {}
            shows  = _xw_tmdb("/tv/popular")    or {}
            return jsonify({
                "movies": _xw_mark_watchlist([_xw_map_tmdb(r, "movie") for r in movies.get("results", []) if r.get("poster_path")]),
                "shows":  _xw_mark_watchlist([_xw_map_tmdb(r, "tv")    for r in shows.get("results",  []) if r.get("poster_path")]),
            })

        @web_bp.route("/media/upcoming", methods=["GET"])
        def web_media_upcoming():
            data = _xw_tmdb("/movie/upcoming") or {}
            items = [_xw_map_tmdb(r, "movie") for r in data.get("results", []) if r.get("poster_path")]
            return jsonify(_xw_mark_watchlist(items))

        # ── Server items (Jellyfin / Emby / Plex) ────────────────────────────
        @web_bp.route("/media/server-items", methods=["GET"])
        def web_server_items():
            blob = _xw_blob()
            connections = [c for c in _xw_connections(blob) if c.get("enabled")]
            if not connections:
                return jsonify([])
            conn = connections[0]
            kind       = conn.get("serverKind", "JELLYFIN")
            server_url = conn.get("serverUrl", "").rstrip("/")
            token      = conn.get("accessToken", "")
            user_id    = conn.get("userId", "")
            if kind in ("JELLYFIN", "EMBY"):
                try:
                    r = _http.get(
                        f"{server_url}/Users/{user_id}/Items",
                        params={"SortBy": "DateCreated", "SortOrder": "Descending",
                                "IncludeItemTypes": "Movie,Series", "Recursive": "true",
                                "Fields": "Overview,ProviderIds,PrimaryImageAspectRatio",
                                "ImageTypeLimit": "1", "EnableImageTypes": "Primary,Backdrop", "Limit": "20"},
                        headers={"X-Emby-Token": token, "Accept": "application/json"},
                        timeout=10,
                    )
                    r.raise_for_status()
                    items = []
                    for it in r.json().get("Items", []):
                        iid = it.get("Id", "")
                        tmdb_id = it.get("ProviderIds", {}).get("Tmdb") or iid
                        items.append({
                            "id": tmdb_id, "title": it.get("Name", ""),
                            "mediaType": "movie" if it.get("Type") == "Movie" else "show",
                            "image": f"/xadarr/api/media/jf-image/{iid}/Primary" if iid else "",
                            "backdropUrl": f"/xadarr/api/media/jf-image/{iid}/Backdrop" if iid else "",
                            "overview": it.get("Overview", ""), "year": it.get("ProductionYear", ""),
                            "inWatchlist": False,
                        })
                    return jsonify(_xw_mark_watchlist(items))
                except Exception as exc:
                    return jsonify({"error": str(exc)}), 502
            elif kind == "PLEX":
                try:
                    r = _http.get(f"{server_url}/library/recentlyAdded",
                                  params={"X-Plex-Token": token},
                                  headers={"Accept": "application/json"}, timeout=10)
                    r.raise_for_status()
                    media_list = r.json().get("MediaContainer", {}).get("Metadata", [])[:20]
                    items = []
                    for it in media_list:
                        guids = it.get("Guid", [])
                        tmdb_id = next((g["id"].split("//")[-1] for g in guids if "tmdb" in g.get("id", "")), it.get("ratingKey", ""))
                        thumb = it.get("thumb", "")
                        art   = it.get("art", "")
                        items.append({
                            "id": tmdb_id, "title": it.get("title", ""),
                            "mediaType": "movie" if it.get("type") == "movie" else "show",
                            "image": f"{server_url}{thumb}?X-Plex-Token={token}" if thumb else "",
                            "backdropUrl": f"{server_url}{art}?X-Plex-Token={token}" if art else "",
                            "overview": it.get("summary", ""), "year": it.get("year", ""),
                            "inWatchlist": False,
                        })
                    return jsonify(_xw_mark_watchlist(items))
                except Exception as exc:
                    return jsonify({"error": str(exc)}), 502
            return jsonify([])

        @web_bp.route("/media/jf-image/<item_id>/<image_type>", methods=["GET"])
        def web_jf_image(item_id, image_type):
            blob = _xw_blob()
            conn = next((c for c in _xw_connections(blob)
                         if c.get("enabled") and c.get("serverKind") in ("JELLYFIN", "EMBY")), None)
            if not conn:
                return "No server", 404
            server_url = conn.get("serverUrl", "").rstrip("/")
            token = conn.get("accessToken", "")
            size = "maxHeight=300" if image_type == "Primary" else "maxHeight=500"
            url = f"{server_url}/Items/{item_id}/Images/{image_type}?{size}&api_key={token}"
            try:
                r = _http.get(url, timeout=8)
                r.raise_for_status()
                resp = Response(r.content, content_type=r.headers.get("Content-Type", "image/jpeg"))
                resp.headers["Cache-Control"] = "public, max-age=86400"
                return resp
            except Exception:
                return "Image not found", 404

        # ── Cameras (Neolink) ────────────────────────────────────────────────
        @web_bp.route("/cameras/list", methods=["GET"])
        def web_cameras_list():
            blob = _xw_blob()
            cfg = _get_neolink_config(blob)
            if not cfg["url"]:
                return jsonify([])
            try:
                r = _neolink_get(cfg, "/api/cameras")
                if r is None:
                    return jsonify({"error": "neolink auth failed"}), 502
                cameras = [
                    {"name": cam["name"], "snapshotUrl": f"/xadarr/api/cameras/snapshot/{cam['name']}"}
                    for cam in r.json()
                ]
                return jsonify(cameras)
            except Exception as exc:
                return jsonify({"error": str(exc)}), 502

        @web_bp.route("/cameras/snapshot/<camera_name>", methods=["GET"])
        def web_camera_snapshot(camera_name):
            cfg = _get_neolink_config(_xw_blob())
            live = _neolink_live_snapshot(camera_name, cfg) if cfg["url"] else None
            if live:
                resp = Response(live, mimetype="image/jpeg")
                resp.headers["Cache-Control"] = "no-cache"
                return resp
            # Live RTSP grab failed (camera offline, ffmpeg missing, etc.) — fall
            # back to the most recent event's thumbnail (folders are named so
            # lexical sort == chronological).
            cam_dir = NEOLINK_RECORDINGS_DIR / camera_name
            if not cam_dir.is_dir():
                return "No recordings for camera", 404
            try:
                for date_dir in sorted((d for d in cam_dir.iterdir() if d.is_dir()), reverse=True):
                    detections_dir = date_dir / "detections"
                    if not detections_dir.is_dir():
                        continue
                    for event_dir in sorted((d for d in detections_dir.iterdir() if d.is_dir()), reverse=True):
                        if (event_dir / "thumb.jpg").exists():
                            resp = send_from_directory(str(event_dir), "thumb.jpg", mimetype="image/jpeg")
                            resp.headers["Cache-Control"] = "no-cache"
                            return resp
                return "No thumbnail available", 404
            except Exception as exc:
                return str(exc), 502

        @web_bp.route("/cameras/ws-token", methods=["GET"])
        def web_cameras_ws_token():
            blob = _xw_blob()
            cfg = _get_neolink_config(blob)
            if not cfg["url"]:
                return jsonify({"error": "neolink not configured"}), 503
            token = _neolink_token(cfg)
            if not token:
                return jsonify({"error": "neolink auth failed"}), 502
            ws_base = cfg["url"].replace("https://", "wss://").replace("http://", "ws://")
            return jsonify({"token": token, "wsBase": ws_base})

        def _serve_neolink_event_asset(event_id: str, filename: str, mimetype: str):
            # event ids look like "camera~YYYY-MM-DD~HHMMSS-hash", matching the
            # on-disk layout recordings/<camera>/<date>/detections/<HHMMSS-hash>/
            parts = event_id.split("~")
            if len(parts) != 3:
                return "Bad event id", 400
            camera, date, event_folder = parts
            event_dir = NEOLINK_RECORDINGS_DIR / camera / date / "detections" / event_folder
            if not (event_dir / filename).exists():
                return "Not found", 404
            return send_from_directory(str(event_dir), filename, mimetype=mimetype)

        @web_bp.route("/cameras/events/<event_id>/thumb.jpg", methods=["GET"])
        def web_camera_event_thumb(event_id):
            return _serve_neolink_event_asset(event_id, "thumb.jpg", "image/jpeg")

        @web_bp.route("/cameras/events/<event_id>/clip.mp4", methods=["GET"])
        def web_camera_event_clip(event_id):
            return _serve_neolink_event_asset(event_id, "clip.mp4", "video/mp4")

        # ── Episeerr integration ───────────────────────────────────────────────
        @web_bp.route("/episeerr/pending", methods=["GET"])
        def web_episeerr_pending():
            try:
                from settings_db import get_all_pending_requests
                rows = get_all_pending_requests()
            except Exception:
                return jsonify([]), 200
            return jsonify([{
                "id": r.get("id"), "seriesId": r.get("series_id"),
                "title": r.get("title", ""), "tmdbId": r.get("tmdb_id"),
                "tvdbId": r.get("tvdb_id"), "poster": None,
                "createdAt": r.get("created_at"),
            } for r in rows]), 200

        @web_bp.route("/episeerr/rules", methods=["GET"])
        def web_episeerr_rules():
            try:
                from episeerr import load_config
                config = load_config()
                rules = config.get("rules", {})
                result = [{"id": k, "name": v.get("display_name") or k.replace("_", " ").title(),
                           "description": v.get("description", "")}
                          for k, v in rules.items()]
                result.sort(key=lambda x: x["name"])
                return jsonify(result)
            except Exception:
                return jsonify([]), 200

        @web_bp.route("/episeerr/assign", methods=["POST"])
        def web_episeerr_assign():
            body = request.get_json(force=True) or {}
            tmdb_id  = str(body.get("tmdb_id", "")).strip()
            rule_id  = str(body.get("rule_id", "")).strip()
            if not tmdb_id or not rule_id:
                return jsonify({"success": False, "error": "tmdb_id and rule_id required"}), 400
            try:
                from episeerr import load_config, save_config
                from settings_db import find_pending_request_by_tmdb
                config = load_config()
                if rule_id not in config.get("rules", {}):
                    return jsonify({"success": False, "error": f"Unknown rule: {rule_id}"}), 400
                req = find_pending_request_by_tmdb(tmdb_id)
                if not req:
                    return jsonify({"success": False, "error": "No pending request found"}), 404
                series_id = str(req.get("series_id", ""))
                if not series_id:
                    return jsonify({"success": False, "error": "No series_id on pending request"}), 400
                config["rules"][rule_id].setdefault("series", {})[series_id] = {"activity_date": None}
                save_config(config)
                return jsonify({"success": True})
            except Exception as exc:
                return jsonify({"success": False, "error": str(exc)}), 500

        # ── Webhook test ─────────────────────────────────────────────────────
        @web_bp.route("/webhook/test", methods=["POST"])
        def web_webhook_test():
            body = request.get_json(force=True) or {}
            target_url = body.get("url", "").strip()
            events = body.get("events") or _XW_ALL_EVENTS
            if not target_url:
                return jsonify({"ok": False, "error": "No URL specified"}), 400
            blob = _load_json(_SETTINGS_FILE, {})
            req_headers = {"Content-Type": "application/json", **(blob.get("webhook_headers") or {})}
            event_name = events[0] if events else "start"
            payload = {"event": event_name, "title": "Test Event", "media_type": "episode", "progress_percent": 0}
            try:
                r = _http.post(target_url, json=payload, headers=req_headers, timeout=5)
                _xw_log_webhook({"timestamp": datetime.now(timezone.utc).isoformat(),
                                  "event": event_name, "url": target_url,
                                  "status_code": r.status_code, "success": r.ok, "error": None})
                return jsonify({"ok": r.ok, "status_code": r.status_code})
            except Exception as exc:
                _xw_log_webhook({"timestamp": datetime.now(timezone.utc).isoformat(),
                                  "event": event_name, "url": target_url,
                                  "status_code": None, "success": False, "error": str(exc)})
                return jsonify({"ok": False, "error": str(exc)})

        @web_bp.route("/webhook/log", methods=["GET"])
        def web_webhook_log():
            return jsonify(_load_json(_WEBHOOK_LOG_FILE, [])[:20])

        # ── Player state + SSE ────────────────────────────────────────────────
        @web_bp.route("/player/state", methods=["GET"])
        def web_player_state():
            return jsonify(_player_state)

        @web_bp.route("/player/events", methods=["GET"])
        def web_player_events():
            q: queue.Queue = queue.Queue(maxsize=10)
            with _sse_lock:
                _sse_queues.append(q)

            def generate():
                yield "data: " + json.dumps(_player_state) + "\n\n"
                try:
                    while True:
                        try:
                            yield q.get(timeout=30)
                        except queue.Empty:
                            yield ": keepalive\n\n"
                except GeneratorExit:
                    pass
                finally:
                    with _sse_lock:
                        if q in _sse_queues:
                            _sse_queues.remove(q)

            return Response(
                stream_with_context(generate()),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        # ── Sonarr proxy helpers ──────────────────────────────────────────────
        def _sonarr_series_status():
            """Return episode statuses for a series season via Sonarr API."""
            import requests as _req
            from settings_db import get_sonarr_config
            tvdb_id = request.args.get("tvdbId", "")
            season  = request.args.get("season",  "")
            if not tvdb_id or not season:
                return jsonify({"error": "tvdbId and season are required"}), 400
            try:
                season_num = int(season)
            except ValueError:
                return jsonify({"error": "season must be an integer"}), 400
            cfg = get_sonarr_config()
            sonarr_url = (cfg.get("url") or "").rstrip("/")
            api_key    = cfg.get("api_key") or ""
            if not sonarr_url or not api_key:
                return jsonify({"error": "Sonarr not configured"}), 503
            headers = {"X-Api-Key": api_key}
            try:
                # Resolve TVDB ID → Sonarr series ID
                r = _req.get(f"{sonarr_url}/api/v3/series?tvdbId={tvdb_id}", headers=headers, timeout=10)
                r.raise_for_status()
                series_list = r.json()
                if not series_list:
                    return jsonify({"episodes": {}})
                series_id = series_list[0]["id"]

                # Fetch episodes for this season
                r = _req.get(
                    f"{sonarr_url}/api/v3/episode?seriesId={series_id}&seasonNumber={season_num}",
                    headers=headers, timeout=10
                )
                r.raise_for_status()
                episodes = r.json()

                # Fetch queue to find downloading episodes
                r = _req.get(f"{sonarr_url}/api/v3/queue?seriesId={series_id}&pageSize=100", headers=headers, timeout=10)
                r.raise_for_status()
                queue_records = r.json().get("records", [])
                queued = {}  # episode_id → progress %
                for rec in queue_records:
                    ep_id = rec.get("episodeId")
                    if ep_id is None:
                        continue
                    size     = rec.get("size", 0) or 0
                    left     = rec.get("sizeleft", size) or size
                    progress = round((1 - left / size) * 100, 1) if size > 0 else 0.0
                    queued[ep_id] = progress

                result = {}
                for ep in episodes:
                    ep_num  = ep.get("episodeNumber")
                    ep_id   = ep.get("id")
                    has_file    = ep.get("hasFile", False)
                    monitored   = ep.get("monitored", False)
                    air_date    = ep.get("airDateUtc") or ep.get("airDate") or ""
                    from datetime import datetime, timezone
                    aired = False
                    if air_date:
                        try:
                            aired = datetime.fromisoformat(air_date.replace("Z", "+00:00")) <= datetime.now(timezone.utc)
                        except Exception:
                            aired = True
                    if ep_id in queued:
                        status = "queued"
                        progress = queued[ep_id]
                    elif has_file:
                        status = "available"
                        progress = 0.0
                    elif aired:
                        # "missing" regardless of Sonarr's own `monitored` flag —
                        # Episeerr's rules often only monitor the next N episodes at
                        # a time, but a manual search here is a deliberate user
                        # override, not automatic RSS/indexer monitoring, so an
                        # aired-but-unmonitored episode should still be searchable
                        # instead of silently showing no badge at all.
                        status = "missing"
                        progress = 0.0
                    elif monitored:
                        status = "monitored"
                        progress = 0.0
                    else:
                        status = "unmonitored"
                        progress = 0.0
                    result[str(ep_num)] = {"status": status, "progress": progress}
                return jsonify({"episodes": result})
            except Exception as e:
                return jsonify({"error": str(e)}), 500

        def _sonarr_episode_search():
            """Trigger a Sonarr episode search by TVDB ID + season + episode number."""
            import requests as _req
            from settings_db import get_sonarr_config
            data     = request.get_json(silent=True) or {}
            tvdb_id  = str(data.get("tvdbId", ""))
            season   = data.get("season")
            episode  = data.get("episode")
            if not tvdb_id or season is None or episode is None:
                return jsonify({"success": False, "error": "tvdbId, season, episode are required"}), 400
            cfg = get_sonarr_config()
            sonarr_url = (cfg.get("url") or "").rstrip("/")
            api_key    = cfg.get("api_key") or ""
            if not sonarr_url or not api_key:
                return jsonify({"success": False, "error": "Sonarr not configured"}), 503
            headers = {"X-Api-Key": api_key}
            try:
                r = _req.get(f"{sonarr_url}/api/v3/series?tvdbId={tvdb_id}", headers=headers, timeout=10)
                r.raise_for_status()
                series_list = r.json()
                if not series_list:
                    return jsonify({"success": False, "error": "Series not found in Sonarr"})
                series_id = series_list[0]["id"]
                r = _req.get(
                    f"{sonarr_url}/api/v3/episode?seriesId={series_id}&seasonNumber={season}",
                    headers=headers, timeout=10
                )
                r.raise_for_status()
                eps = [e for e in r.json() if e.get("episodeNumber") == episode]
                if not eps:
                    return jsonify({"success": False, "error": "Episode not found"})
                ep_id = eps[0]["id"]
                # Manually searching an episode Sonarr isn't currently monitoring
                # (Episeerr's rules often only monitor the next N episodes at a time)
                # still needs monitored=True, or Sonarr's import decision-making can
                # skip a release it otherwise finds — this is a deliberate user
                # override of that monitoring state, not a bypass of it.
                if not eps[0].get("monitored", False):
                    _req.put(
                        f"{sonarr_url}/api/v3/episode/monitor",
                        json={"episodeIds": [ep_id], "monitored": True},
                        headers=headers, timeout=10
                    )
                r = _req.post(
                    f"{sonarr_url}/api/v3/command",
                    json={"name": "EpisodeSearch", "episodeIds": [ep_id]},
                    headers=headers, timeout=10
                )
                r.raise_for_status()
                return jsonify({"success": True})
            except Exception as e:
                return jsonify({"success": False, "error": str(e)}), 500

        def _sonarr_episode_delete():
            """Delete one episode's file by TVDB ID + season + episode number —
            couch-triggered "remove this episode" from the Xadarr Details screen,
            same resolution steps as _sonarr_episode_search."""
            import requests as _req
            from settings_db import get_sonarr_config
            data     = request.get_json(silent=True) or {}
            tvdb_id  = str(data.get("tvdbId", ""))
            season   = data.get("season")
            episode  = data.get("episode")
            if not tvdb_id or season is None or episode is None:
                return jsonify({"success": False, "error": "tvdbId, season, episode are required"}), 400
            cfg = get_sonarr_config()
            sonarr_url = (cfg.get("url") or "").rstrip("/")
            api_key    = cfg.get("api_key") or ""
            if not sonarr_url or not api_key:
                return jsonify({"success": False, "error": "Sonarr not configured"}), 503
            headers = {"X-Api-Key": api_key}
            try:
                r = _req.get(f"{sonarr_url}/api/v3/series?tvdbId={tvdb_id}", headers=headers, timeout=10)
                r.raise_for_status()
                series_list = r.json()
                if not series_list:
                    return jsonify({"success": False, "error": "Series not found in Sonarr"})
                series_id = series_list[0]["id"]
                r = _req.get(
                    f"{sonarr_url}/api/v3/episode?seriesId={series_id}&seasonNumber={season}",
                    headers=headers, timeout=10
                )
                r.raise_for_status()
                eps = [e for e in r.json() if e.get("episodeNumber") == episode]
                if not eps:
                    return jsonify({"success": False, "error": "Episode not found"})
                episode_file_id = eps[0].get("episodeFileId")
                if not episode_file_id:
                    return jsonify({"success": False, "error": "Episode has no file"}), 400
                r = _req.delete(
                    f"{sonarr_url}/api/v3/episodeFile/{episode_file_id}",
                    headers=headers, timeout=15
                )
                if not r.ok:
                    return jsonify({"success": False, "error": f"Sonarr delete failed: {r.status_code}"}), 500
                return jsonify({"success": True})
            except Exception as e:
                return jsonify({"success": False, "error": str(e)}), 500

        def _sonarr_calendar():
            """Upcoming episodes across all monitored series, for the Xadarr Upcoming row."""
            import requests as _req
            from datetime import datetime, timedelta, timezone
            from settings_db import get_sonarr_config
            days = int(request.args.get("days", "180"))
            cfg = get_sonarr_config()
            sonarr_url = (cfg.get("url") or "").rstrip("/")
            api_key = cfg.get("api_key") or ""
            if not sonarr_url or not api_key:
                return jsonify({"error": "Sonarr not configured"}), 503
            headers = {"X-Api-Key": api_key}
            start = datetime.now(timezone.utc).date().isoformat()
            end = (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()
            try:
                # Default (monitored-only) calendar: a show with messy/partial
                # monitoring state (some episodes downloaded out of order, most
                # unmonitored) should not surface a stale "next" episode just because
                # unmonitored=true widened the query. Sonarr's own monitored flag on
                # the episode is the simplest, most honest signal for "this is really
                # coming up next" for a show Joe is tracking.
                r = _req.get(
                    f"{sonarr_url}/api/v3/calendar?start={start}&end={end}&includeSeries=true",
                    headers=headers, timeout=15,
                )
                r.raise_for_status()
                entries = []
                for ep in r.json():
                    series = ep.get("series") or {}
                    if not series.get("monitored", False):
                        continue
                    if ep.get("hasFile", False):
                        continue
                    season_num = ep.get("seasonNumber", 0)
                    if season_num == 0:
                        continue
                    series_id = series.get("id")
                    # Sonarr's own cached cover - matches what Sonarr's UI shows for this
                    # series. More reliable than the `images[].remoteUrl` TheTVDB gives
                    # back in the calendar payload, which has been seen returning
                    # mismatched artwork for some series.
                    poster = (
                        f"{sonarr_url}/api/v3/mediacover/{series_id}/poster.jpg?apikey={api_key}"
                        if series_id else None
                    )
                    entries.append({
                        "seriesId": series_id,
                        "tvdbId": series.get("tvdbId"),
                        "title": series.get("title", ""),
                        "season": season_num,
                        "episode": ep.get("episodeNumber", 0),
                        "episodeTitle": ep.get("title", ""),
                        "airDate": ep.get("airDateUtc") or ep.get("airDate") or "",
                        "poster": poster,
                    })
                return jsonify({"episodes": entries})
            except Exception as e:
                return jsonify({"error": str(e)}), 500

        def _sonarr_guide_schedule():
            """
            Bulk per-show schedule for Xadarr's synthetic "Shows" guide channel: for every
            monitored Sonarr series, the next unwatched-but-downloaded episode ("now") and
            whichever comes right after it ("next") -- downloaded if already grabbed, otherwise
            its real air date. A fully caught-up show (nothing unwatched-and-downloaded) is still
            included with "now": null and "lastPlayed" set to its most recently watched episode,
            so it stays visible rather than disappearing -- Joe, 2026-09-29: "I'd like to see all
            shows if just to know". The client sorts those to the bottom of the row.

            Deliberately self-contained (own direct Sonarr + Plex HTTP calls, no import from
            episeerr.py/media_processor.py/integrations/plex.py) per Joe's explicit ask not to
            touch Episeerr's core integration files for this feature -- only this file changes.

            Cached in-memory for a few minutes: unlike _sonarr_calendar()'s single bulk Sonarr
            call, this fans out one call per monitored series (Sonarr's API has no bulk
            per-episode endpoint), so it shouldn't re-run on every guide load.
            """
            import requests as _req
            from settings_db import get_sonarr_config, get_plex_config

            # ?tvdbId=N computes just that one show, uncached -- the Details screen's Play
            # target uses it so Details and the guide can never disagree about "next"
            # (they did: two separately-written heuristics, e.g. Ted Lasso 2026-09-30).
            only_tvdb = request.args.get("tvdbId", type=int)

            now_ts = time.time()
            cached = _guide_schedule_cache.get("data")
            cached_at = _guide_schedule_cache.get("at", 0.0)
            force_refresh = request.args.get("refresh") == "1"
            if only_tvdb is None and not force_refresh and cached is not None and (now_ts - cached_at) < _GUIDE_SCHEDULE_TTL_SECONDS:
                return jsonify({"shows": cached})

            cfg = get_sonarr_config()
            sonarr_url = (cfg.get("url") or "").rstrip("/")
            api_key = cfg.get("api_key") or ""
            if not sonarr_url or not api_key:
                return jsonify({"error": "Sonarr not configured"}), 503
            headers = {"X-Api-Key": api_key}

            try:
                series_resp = _req.get(f"{sonarr_url}/api/v3/series", headers=headers, timeout=20)
                series_resp.raise_for_status()
                all_series = series_resp.json()
            except Exception as e:
                return jsonify({"error": str(e)}), 500
            if only_tvdb is not None:
                all_series = [s_ for s_ in all_series if s_.get("tvdbId") == only_tvdb]

            # Watched state is the UNION of two independently-imperfect sources -- neither one
            # alone is reliable. Confirmed live 2026-09-29 on a show with real watch history:
            # Plex's own viewCount had gaps (several genuinely-watched episodes showed
            # completely unwatched), while Xadarr's own webhook history (xadarr_history.json)
            # only covers a rolling ~500-event window across ALL content, so it correctly found
            # one very recent episode but had already lost everything older. Joe tested both
            # live: Plex's (still gappy) view landed on E6, Xadarr's history-only view landed on
            # E1 -- Plex's broader-but-gappy signal beat the narrower-but-precise one, so this
            # takes both and unions them rather than picking a single "winner" source.
            plex_cfg = get_plex_config() if _xw_plex_configured() else None
            plex_episodes_by_title: Dict[str, list] = {}

            def _plex_episodes(series_title: str) -> list:
                if series_title in plex_episodes_by_title:
                    return plex_episodes_by_title[series_title]
                leaves: list = []
                if plex_cfg and plex_cfg.get("url") and plex_cfg.get("api_key"):
                    try:
                        purl = plex_cfg["url"].rstrip("/")
                        token = plex_cfg["api_key"]
                        # Sonarr disambiguates same-name shows with a year ("Scrubs (2026)"),
                        # and Plex's search finds nothing for that string, so marks made in
                        # Plex never reached the guide (Joe, 2026-10-03). Retry without the year,
                        # preferring a hit from that year when there's more than one.
                        year_m = re.search(r"\s*\((\d{4})\)\s*$", series_title)
                        queries = [series_title] + ([series_title[:year_m.start()]] if year_m else [])
                        show_hit = None
                        for q in queries:
                            search = _req.get(
                                f"{purl}/search",
                                params={"query": q, "X-Plex-Token": token},
                                headers={"Accept": "application/json"}, timeout=10,
                            )
                            search.raise_for_status()
                            hits = [h for h in search.json().get("MediaContainer", {}).get("Metadata", [])
                                    if h.get("type") == "show"]
                            if year_m:
                                hits.sort(key=lambda h: 0 if str(h.get("year")) == year_m.group(1) else 1)
                            if hits:
                                show_hit = hits[0]
                                break
                        if show_hit:
                            leaves_resp = _req.get(
                                f"{purl}/library/metadata/{show_hit['ratingKey']}/allLeaves",
                                headers={"X-Plex-Token": token, "Accept": "application/json"},
                                timeout=15,
                            )
                            leaves_resp.raise_for_status()
                            leaves = leaves_resp.json().get("MediaContainer", {}).get("Metadata", [])
                    except Exception as exc:
                        logger.debug(f"[Xadarr] guide-schedule: Plex lookup failed for {series_title!r}: {exc}")
                plex_episodes_by_title[series_title] = leaves
                return leaves

            _history_cache: list = _load_json(_HISTORY_FILE, [])
            _activity_watched: list = _load_json(_WATCHED_ACTIVITY_FILE, [])
            _completion_threshold = _get_completion_threshold() / 100.0
            watched_episodes_by_title: Dict[str, set] = {}
            # Most recent watch activity per show (epoch seconds), from the same three sources, for
            # every show -- not just caught-up ones. Exposed as "lastWatchedAt" so a client can tell
            # shows being watched now from ones with an episode waiting for weeks (Free My TV's Up
            # Next, Joe 2026-10-25). Kept apart from "lastPlayed", which Xadarr reads as "caught up".
            last_watched_at: Dict[str, float] = {}

            def _seen_at(series_title: str, ts) -> None:
                try:
                    if isinstance(ts, str):
                        ts = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
                    ts = float(ts or 0)
                except Exception:
                    return
                if ts > last_watched_at.get(series_title, 0):
                    last_watched_at[series_title] = ts

            def _watched_episodes(series_title: str) -> set:
                if series_title in watched_episodes_by_title:
                    return watched_episodes_by_title[series_title]
                watched: set = set()
                for ep in _plex_episodes(series_title):
                    if ep.get("viewCount", 0):
                        watched.add((ep.get("parentIndex"), ep.get("index")))
                        _seen_at(series_title, ep.get("lastViewedAt"))
                for record in _history_cache:
                    if record.get("event") not in ("progress", "stop", "finish") or record.get("title") != series_title:
                        continue
                    _seen_at(series_title, record.get("timestamp"))
                    duration = record.get("durationMs") or 0
                    position = record.get("positionMs") or 0
                    if duration <= 0 or position / duration < _completion_threshold:
                        continue
                    m = re.match(r"^S(\d+)E(\d+)", record.get("episodeTitle") or "", re.IGNORECASE)
                    if m:
                        watched.add((int(m.group(1)), int(m.group(2))))
                for ev in _activity_watched:
                    if ev.get("series_title") == series_title and ev.get("season") and ev.get("episode"):
                        watched.add((int(ev["season"]), int(ev["episode"])))
                        _seen_at(series_title, ev.get("timestamp"))
                watched_episodes_by_title[series_title] = watched
                return watched

            # Same "newest episode added" ordering the Xadarr "All Shows" library browser
            # already uses (episeerr.py's api_sonarr_all_series -- not imported here per the
            # self-contained constraint, but same bulk-history technique: one call, not
            # per-series). Joe, 2026-09-29: "the order should also be like in the shows view".
            last_episode_added: Dict[int, str] = {}
            try:
                history_resp = _req.get(
                    f"{sonarr_url}/api/v3/history", headers=headers,
                    params={"page": 1, "pageSize": 1000, "sortKey": "date", "sortDirection": "descending"},
                    timeout=15,
                )
                if history_resp.ok:
                    for record in history_resp.json().get("records", []):
                        if record.get("eventType") != "downloadFolderImported":
                            continue
                        sid = record.get("seriesId")
                        date = record.get("date")
                        if sid is None or not date:
                            continue
                        last_episode_added.setdefault(sid, date)
            except Exception as exc:
                logger.debug(f"[Xadarr] guide-schedule: history fetch failed: {exc}")

            # Assigned Episeerr rule per series, for the guide's "Change Rule" action.
            rule_by_series: Dict[str, str] = {}
            try:
                from episeerr import load_config
                for rule_key, rule_details in (load_config().get("rules") or {}).items():
                    for sid in (rule_details.get("series") or {}):
                        rule_by_series[str(sid)] = rule_key
            except Exception as exc:
                logger.debug(f"[Xadarr] guide-schedule: rule lookup failed: {exc}")

            shows = []
            for series in all_series:
                # A show with anything on disk is in the library, whatever its Sonarr
                # monitored flag says (Joe, 2026-12-27: rule-picked adds came in unmonitored
                # and silently vanished from the guide).
                if not series.get("monitored", False) and not (series.get("statistics") or {}).get("episodeFileCount", 0):
                    continue
                series_id = series.get("id")
                title = series.get("title", "")
                tvdb_id = series.get("tvdbId")

                try:
                    ep_resp = _req.get(
                        f"{sonarr_url}/api/v3/episode", headers=headers,
                        # includeEpisodeFile: the file's dateAdded, so the guide can say when
                        # the ready episode actually landed next to when it aired.
                        params={"seriesId": series_id, "includeEpisodeFile": "true"}, timeout=20,
                    )
                    ep_resp.raise_for_status()
                    episodes = ep_resp.json()
                except Exception as exc:
                    logger.debug(f"[Xadarr] guide-schedule: episode fetch failed for series {series_id}: {exc}")
                    continue

                ordered = sorted(
                    (e for e in episodes if e.get("seasonNumber", 0) > 0),
                    key=lambda e: (e["seasonNumber"], e["episodeNumber"]),
                )
                if not ordered:
                    continue

                watched = _watched_episodes(title)

                # High-water mark, not "first unwatched": every watched signal has gaps
                # (Plex never received Xadarr's in-app plays until 496772e), so an old gap --
                # Ted Lasso S4: E2+E5 marked, E1/E3/E4 not -- pinned NOW to S4E1. Shows are
                # watched in order, and with Episeerr's one-at-a-time rules the disk usually
                # holds just [last watched, next], so "first file after the latest watched
                # episode" is the right answer and immune to holes behind it.
                watermark = max(watched) if watched else None
                now_ep = next(
                    (e for e in ordered
                     if e.get("hasFile")
                     and (watermark is None or (e["seasonNumber"], e["episodeNumber"]) > watermark)),
                    None,
                )

                entry = {
                    "seriesId": series_id,
                    "tvdbId": tvdb_id,
                    "title": title,
                    # 16:9 backdrop for the guide's preview box (Sonarr's own cached fanart,
                    # same URL style _sonarr_calendar uses for posters).
                    "fanart": f"{sonarr_url}/api/v3/mediacover/{series_id}/fanart.jpg?apikey={api_key}",
                    "overview": series.get("overview", ""),
                    "rule": rule_by_series.get(str(series_id)),
                    "tmdbId": series.get("tmdbId"),
                    # Most recent episode import, for "latest download" picks in the app.
                    "lastAdded": last_episode_added.get(series_id),
                    "now": None,
                    "next": None,
                    "lastPlayed": None,
                    "lastWatchedAt": (
                        datetime.fromtimestamp(last_watched_at[title], tz=timezone.utc).isoformat()
                        if last_watched_at.get(title) else None
                    ),
                }

                if now_ep is not None:
                    entry["now"] = {
                        "season": now_ep["seasonNumber"],
                        "episode": now_ep["episodeNumber"],
                        "title": now_ep.get("title", ""),
                        "overview": now_ep.get("overview", ""),
                        # Joe, 2026-12-14: had to open Details to tell a genuinely new episode
                        # from an old one that just downloaded -- the guide shows both dates.
                        "airDate": now_ep.get("airDateUtc") or now_ep.get("airDate") or "",
                        "fileAdded": (now_ep.get("episodeFile") or {}).get("dateAdded") or "",
                    }
                    now_idx = ordered.index(now_ep)
                    next_ep = ordered[now_idx + 1] if now_idx + 1 < len(ordered) else None
                    if next_ep is not None:
                        entry["next"] = {
                            "season": next_ep["seasonNumber"],
                            "episode": next_ep["episodeNumber"],
                            "title": next_ep.get("title", ""),
                            "overview": next_ep.get("overview", ""),
                            "downloaded": bool(next_ep.get("hasFile")),
                            "airDate": next_ep.get("airDateUtc") or next_ep.get("airDate") or "",
                        }
                elif watched:
                    # Fully caught up -- surface the most recently watched episode instead of
                    # dropping the show from the guide entirely. `watched` is now a bare set of
                    # (season, episode) tuples (no per-episode timestamp from the webhook-history
                    # source), so the highest tuple is used as a "most recent" proxy -- reasonable
                    # since shows are watched in order.
                    last_key = max(watched)
                    last_ep = next(
                        (e for e in ordered
                         if (e["seasonNumber"], e["episodeNumber"]) == last_key),
                        None,
                    )
                    if last_ep is not None:
                        entry["lastPlayed"] = {
                            "season": last_ep["seasonNumber"],
                            "episode": last_ep["episodeNumber"],
                            "title": last_ep.get("title", ""),
                            "airDate": last_ep.get("airDateUtc") or last_ep.get("airDate") or "",
                        }
                        # Caught up, but the next episode is known (Tulsa King S4E10 on Friday):
                        # send it as NEXT so the guide says when, and the sort below can lift
                        # shows airing this week (Joe, 2026-12-15).
                        last_idx = ordered.index(last_ep)
                        up_ep = ordered[last_idx + 1] if last_idx + 1 < len(ordered) else None
                        if up_ep is not None:
                            entry["next"] = {
                                "season": up_ep["seasonNumber"],
                                "episode": up_ep["episodeNumber"],
                                "title": up_ep.get("title", ""),
                                "overview": up_ep.get("overview", ""),
                                "downloaded": bool(up_ep.get("hasFile")),
                                "airDate": up_ep.get("airDateUtc") or up_ep.get("airDate") or "",
                            }

                shows.append(entry)

            # Two stable sorts, applied in order (Python's sort is stable, so the second pass
            # never disturbs relative order within a group from the first): newest-imported
            # first (matching "All Shows"), THEN -- overriding that -- shows with something
            # watchable right now always ahead of caught-up ones. Joe, 2026-09-29: "the whole
            # point is finding what I can watch now so those should be first" -- recency is
            # only a tiebreaker within each group, never allowed to outrank watchability.
            # Joe, 2026-12-15 (Tires above Stick, Tulsa King buried): the guide opens on
            #   1. episodes that landed in the last week, newest first (Stick tonight),
            #   2. caught-up shows with an episode airing in the next week, soonest first,
            #   3. other ready episodes (backlog), newest download first,
            #   4. the rest.
            # The NOW file's own dateAdded is the download time -- the 1000-record history
            # window leaves most shows with no lastAdded, which made the backlog order random.
            def _ts(raw):
                if not raw:
                    return None
                try:
                    if len(raw) == 10:
                        return datetime.fromisoformat(raw).replace(tzinfo=timezone.utc).timestamp()
                    return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
                except Exception:
                    return None

            week = 7 * 86400

            def _rank(e):
                if e["now"] is not None:
                    added = _ts(e["now"].get("fileAdded")) or _ts(last_episode_added.get(e["seriesId"])) or 0
                    return (0 if now_ts - added <= week else 2, -added)
                nxt = e.get("next")
                airs = _ts(nxt.get("airDate")) if nxt and not nxt.get("downloaded") else None
                if airs is not None and now_ts - 86400 <= airs <= now_ts + week:
                    return (1, airs)
                return (3, -(_ts(last_episode_added.get(e["seriesId"])) or 0))

            shows.sort(key=_rank)

            if only_tvdb is None:
                _guide_schedule_cache["data"] = shows
                _guide_schedule_cache["at"] = now_ts
            return jsonify({"shows": shows})

        def _radarr_guide_schedule():
            """
            Xadarr's movie guide channels (Joe, 2026-09-30): "movies" is every downloaded movie
            (one channel each, unwatched-in-Plex first), "premiering" is monitored movies Radarr
            doesn't have yet, releasing soon or within the last month.
            Self-contained like _sonarr_guide_schedule (direct Radarr + Plex HTTP only).
            """
            import requests as _req
            from settings_db import get_radarr_config, get_plex_config

            now_ts = time.time()
            cached = _movie_guide_cache.get("data")
            if request.args.get("refresh") != "1" and cached is not None and (now_ts - _movie_guide_cache.get("at", 0.0)) < _GUIDE_SCHEDULE_TTL_SECONDS:
                return jsonify(cached)

            cfg = get_radarr_config() or {}
            radarr_url = (cfg.get("url") or "").rstrip("/")
            api_key = cfg.get("api_key") or ""
            if not radarr_url or not api_key:
                return jsonify({"error": "Radarr not configured"}), 503
            try:
                resp = _req.get(f"{radarr_url}/api/v3/movie", headers={"X-Api-Key": api_key}, timeout=20)
                resp.raise_for_status()
                movies = resp.json()
            except Exception as e:
                return jsonify({"error": str(e)}), 500

            watched_tmdb: set = set()
            plex_cfg = get_plex_config() if _xw_plex_configured() else None
            if plex_cfg and plex_cfg.get("url") and plex_cfg.get("api_key"):
                purl = plex_cfg["url"].rstrip("/")
                ph = {"X-Plex-Token": plex_cfg["api_key"], "Accept": "application/json"}
                try:
                    sections = _req.get(f"{purl}/library/sections", headers=ph, timeout=10).json()
                    for sec in sections.get("MediaContainer", {}).get("Directory", []):
                        if sec.get("type") != "movie":
                            continue
                        items = _req.get(
                            f"{purl}/library/sections/{sec['key']}/all",
                            params={"includeGuids": 1}, headers=ph, timeout=20,
                        ).json().get("MediaContainer", {}).get("Metadata", [])
                        for it in items:
                            if not it.get("viewCount"):
                                continue
                            for g in it.get("Guid", []):
                                gid = g.get("id", "")
                                if gid.startswith("tmdb://"):
                                    try:
                                        watched_tmdb.add(int(gid[7:]))
                                    except ValueError:
                                        pass
                except Exception as exc:
                    logger.debug(f"[Xadarr] movie guide: Plex watched lookup failed: {exc}")

            def _poster(m, kind="poster"):
                for img in m.get("images", []):
                    if img.get("coverType") == kind:
                        return img.get("remoteUrl") or ""
                return ""

            # One guide channel per downloaded movie (Joe, 2026-09-30: "every movie is a channel
            # is better easier" -- replaced the back-to-back Watch Now timeline). Unwatched
            # first, newest added first within each group.
            local_now = datetime.now().astimezone()
            downloaded = [m for m in movies if m.get("hasFile") and m.get("tmdbId")]
            downloaded.sort(key=lambda m: m.get("added") or "", reverse=True)
            downloaded.sort(key=lambda m: m["tmdbId"] in watched_tmdb)
            library = [{
                "radarrId": m.get("id"),
                "tmdbId": m["tmdbId"],
                "title": m.get("title", ""),
                "year": m.get("year"),
                "overview": m.get("overview", ""),
                "fanart": _poster(m, "fanart"),
                "runtime": m.get("runtime") or 0,
                "watched": m["tmdbId"] in watched_tmdb,
                "lastAdded": (m.get("movieFile") or {}).get("dateAdded") or m.get("added"),
            } for m in downloaded]

            def _release(m):
                today = local_now.date().isoformat()
                dates = [m.get(k) for k in ("digitalRelease", "physicalRelease", "inCinemas")]
                dates = [d[:10] for d in dates if d]
                future = sorted(d for d in dates if d >= today)
                return future[0] if future else (max(dates) if dates else "")

            premiering = [
                {
                    "radarrId": m.get("id"),
                    "tmdbId": m["tmdbId"],
                    "title": m.get("title", ""),
                    "year": m.get("year"),
                    "overview": m.get("overview", ""),
                    "poster": _poster(m),
                    "fanart": _poster(m, "fanart"),
                    "releaseDate": _release(m),
                }
                for m in movies
                if m.get("monitored") and not m.get("hasFile") and m.get("tmdbId")
            ]
            # Long-released movies Radarr just never found aren't "premiering" -- keep only
            # upcoming ones and those released within the last month.
            from datetime import timedelta as _td
            cutoff = (local_now.date() - _td(days=30)).isoformat()
            premiering = [p_ for p_ in premiering if not p_["releaseDate"] or p_["releaseDate"] >= cutoff]
            premiering.sort(key=lambda x: x["releaseDate"] or "9999")

            data = {"movies": library, "premiering": premiering}
            _movie_guide_cache["data"] = data
            _movie_guide_cache["at"] = now_ts
            return jsonify(data)

        def _watch_next():
            """
            "What to watch now", decided here once for every screen that shows it (Free My TV's
            Up Next, Rendova's Media banners; Joe, 2026-10-26). Ordered lists, each item complete
            (titles, ids, episode, label, images, lastWatchedAt), so clients only display:
              upNext      shows watched in the last ACTIVE_DAYS with a downloaded next episode,
                          most recently watched first
              new         episodes and movies imported in the last NEW_DAYS, not watched yet,
                          newest first, one per title
              dontForget  a downloaded next episode, but last watched over ACTIVE_DAYS ago (or
                          never), oldest first
              airing      monitored, not downloaded, the next AIRING_DAYS (TV from 6 h ago),
                          soonest first
              movies      downloaded unwatched movies, newest first
            Built from _sonarr_guide_schedule (now + lastWatchedAt) and _radarr_guide_schedule
            (watched via Plex), plus Sonarr/Radarr history and calendars. Cached like them;
            ?refresh=1 rebuilds (and refreshes those two as well).
            """
            ACTIVE_DAYS = 21   # watched within this many days = actively watching
            NEW_DAYS = 3       # "new" = imported within this many days
            AIRING_DAYS = 7    # "airing" = within the next this many days
            import requests as _req
            from datetime import timedelta as _td
            from settings_db import get_sonarr_config, get_radarr_config

            now_ts = time.time()
            cached = _watch_next_cache.get("data")
            if request.args.get("refresh") != "1" and cached is not None and (now_ts - _watch_next_cache.get("at", 0.0)) < _GUIDE_SCHEDULE_TTL_SECONDS:
                return jsonify(cached)

            def _json(resp):
                if isinstance(resp, tuple):   # (response, error status)
                    return {}
                return resp.get_json(silent=True) or {}

            guide = _json(_sonarr_guide_schedule()).get("shows") or []
            movie_guide = _json(_radarr_guide_schedule())
            now = datetime.now(timezone.utc)
            local_now = datetime.now().astimezone()

            def _iso(dt):
                return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            def _parse(ts):
                try:
                    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                except Exception:
                    return None

            def _img(images, kind):
                # Public https art (TMDB / TheTVDB), sized for TV cards and phone banners.
                url = next((i.get("remoteUrl") for i in images or [] if i.get("coverType") == kind), None)
                if not url or not url.startswith("https://"):
                    return None
                if "image.tmdb.org/t/p/original" in url:
                    return url.replace("/t/p/original", "/t/p/w780" if kind == "fanart" else "/t/p/w342")
                return url

            def _ep_label(season, episode):
                return f"S{season} E{episode}"

            def _day_label(dt):
                d = (dt.astimezone().date() - local_now.date()).days
                return "Today" if d <= 0 else "Tomorrow" if d == 1 else dt.astimezone().strftime("%a")

            # Sonarr / Radarr lists for ids and images (one call each).
            s_cfg, r_cfg = get_sonarr_config() or {}, get_radarr_config() or {}
            s_url, s_key = (s_cfg.get("url") or "").rstrip("/"), s_cfg.get("api_key") or ""
            r_url, r_key = (r_cfg.get("url") or "").rstrip("/"), r_cfg.get("api_key") or ""
            series_by_id, movies_by_id = {}, {}
            try:
                if s_url and s_key:
                    for se in _req.get(f"{s_url}/api/v3/series", headers={"X-Api-Key": s_key}, timeout=20).json():
                        series_by_id[se.get("id")] = se
            except Exception as exc:
                logger.debug(f"[Xadarr] watch-next: Sonarr series failed: {exc}")
            try:
                if r_url and r_key:
                    for mv in _req.get(f"{r_url}/api/v3/movie", headers={"X-Api-Key": r_key}, timeout=20).json():
                        movies_by_id[mv.get("id")] = mv
            except Exception as exc:
                logger.debug(f"[Xadarr] watch-next: Radarr movies failed: {exc}")
            movie_by_tmdb = {m.get("tmdbId"): m for m in movies_by_id.values() if m.get("tmdbId")}

            def _tv(series_id, season=None, episode=None, episode_title="", label="", when=None, last_watched=None, premiere=False):
                se = series_by_id.get(series_id) or {}
                return {
                    "kind": "tv", "title": se.get("title", ""), "tmdbId": se.get("tmdbId") or None,
                    "tvdbId": se.get("tvdbId") or None, "seriesId": series_id,
                    "season": season, "episode": episode, "episodeTitle": episode_title or "",
                    "label": label, "backdrop": _img(se.get("images"), "fanart"), "poster": _img(se.get("images"), "poster"),
                    "lastWatchedAt": last_watched, "when": when, "premiere": premiere,
                }

            def _movie(m, label="", when=None):
                return {
                    "kind": "movie", "title": m.get("title", ""), "tmdbId": m.get("tmdbId") or None, "tvdbId": None,
                    "radarrId": m.get("id"), "season": None, "episode": None, "episodeTitle": "",
                    "label": label, "backdrop": _img(m.get("images"), "fanart"), "poster": _img(m.get("images"), "poster"),
                    "lastWatchedAt": None, "when": when, "premiere": False, "year": m.get("year"),
                }

            # upNext / dontForget: shows with a downloaded next episode, split by last watched.
            up_next, dont_forget = [], []
            now_by_series = {}
            for g in guide:
                ep = g.get("now")
                if not ep:
                    continue
                now_by_series[g.get("seriesId")] = (ep.get("season"), ep.get("episode"))
                watched = _parse(g.get("lastWatchedAt")) if g.get("lastWatchedAt") else None
                active = watched is not None and now - watched <= _td(days=ACTIVE_DAYS)
                label = _ep_label(ep.get("season"), ep.get("episode"))
                item = _tv(g.get("seriesId"), ep.get("season"), ep.get("episode"), ep.get("title", ""),
                           label if active else f"Don't forget \u00b7 {label}", None, g.get("lastWatchedAt"))
                if not item["title"]:
                    item["title"] = g.get("title", "")
                    item["tmdbId"] = item["tmdbId"] or g.get("tmdbId")
                (up_next if active else dont_forget).append(item)
            up_next.sort(key=lambda x: x["lastWatchedAt"] or "", reverse=True)
            dont_forget.sort(key=lambda x: x["lastWatchedAt"] or "")   # never watched first, then oldest

            # new: imports in the last NEW_DAYS that are still unwatched (at or after the show's "now").
            new = []
            since = _iso(now - _td(days=NEW_DAYS))
            seen_titles = set()
            try:
                if s_url and s_key:
                    hist = _req.get(f"{s_url}/api/v3/history/since", headers={"X-Api-Key": s_key}, timeout=20,
                                    params={"date": since, "eventType": "downloadFolderImported", "includeEpisode": "true"}).json()
                    for h in hist:
                        ep = h.get("episode") or {}
                        sid = h.get("seriesId")
                        key = (ep.get("seasonNumber"), ep.get("episodeNumber"))
                        if sid not in now_by_series or None in key or key < now_by_series[sid]:
                            continue   # caught up, or already past this episode
                        item = _tv(sid, key[0], key[1], ep.get("title", ""), "New \u00b7 " + _ep_label(*key), h.get("date"))
                        new.append(item)
            except Exception as exc:
                logger.debug(f"[Xadarr] watch-next: Sonarr history failed: {exc}")
            watched_movies = {m.get("tmdbId") for m in movie_guide.get("movies") or [] if m.get("watched")}
            try:
                if r_url and r_key:
                    hist = _req.get(f"{r_url}/api/v3/history/since", headers={"X-Api-Key": r_key}, timeout=20,
                                    params={"date": since, "eventType": "downloadFolderImported"}).json()
                    for h in hist:
                        m = movies_by_id.get(h.get("movieId"))
                        if not m or m.get("tmdbId") in watched_movies or not m.get("hasFile"):
                            continue
                        new.append(_movie(m, "New movie", h.get("date")))
            except Exception as exc:
                logger.debug(f"[Xadarr] watch-next: Radarr history failed: {exc}")
            new.sort(key=lambda x: x["when"] or "", reverse=True)
            new_one = []
            for x in new:   # newest first, one per title
                if x["title"] in seen_titles:
                    continue
                seen_titles.add(x["title"])
                new_one.append(x)

            # airing: the next AIRING_DAYS, monitored, not downloaded.
            airing = []
            start, end = _iso(now - _td(hours=6)), _iso(now + _td(days=AIRING_DAYS))
            try:
                if s_url and s_key:
                    cal = _req.get(f"{s_url}/api/v3/calendar", headers={"X-Api-Key": s_key}, timeout=20,
                                   params={"start": start, "end": end, "unmonitored": "false"}).json()
                    for e in cal:
                        if e.get("hasFile") or not e.get("monitored", True) or e.get("seasonNumber", 0) == 0:
                            continue
                        at = _parse(e.get("airDateUtc"))
                        premiere = e.get("episodeNumber") == 1
                        airing.append(_tv(e.get("seriesId"), e.get("seasonNumber"), e.get("episodeNumber"), e.get("title", ""),
                                          "Premiere" if premiere else (_day_label(at) if at else ""), e.get("airDateUtc"), premiere=premiere))
            except Exception as exc:
                logger.debug(f"[Xadarr] watch-next: Sonarr calendar failed: {exc}")
            try:
                if r_url and r_key:
                    cal = _req.get(f"{r_url}/api/v3/calendar", headers={"X-Api-Key": r_key}, timeout=20,
                                   params={"start": start, "end": end, "unmonitored": "false"}).json()
                    for m in cal:
                        if m.get("hasFile"):
                            continue
                        dates = [m.get(k) for k in ("digitalRelease", "physicalRelease", "inCinemas") if m.get(k)]
                        dates = [d for d in dates if start <= d <= end]
                        if not dates:
                            continue
                        # Release dates are calendar dates (00:00Z): label the date itself, not its local time.
                        day = datetime.strptime(min(dates)[:10], "%Y-%m-%d").date()
                        d = (day - local_now.date()).days
                        airing.append(_movie(m, "Today" if d <= 0 else "Tomorrow" if d == 1 else day.strftime("%a"), min(dates)))
            except Exception as exc:
                logger.debug(f"[Xadarr] watch-next: Radarr calendar failed: {exc}")
            airing.sort(key=lambda x: x["when"] or "")

            # movies: downloaded, unwatched, newest first (the movie guide's order and Plex watched state).
            movies = []
            for g in movie_guide.get("movies") or []:
                if g.get("watched"):
                    continue
                m = movie_by_tmdb.get(g.get("tmdbId")) or {"title": g.get("title"), "tmdbId": g.get("tmdbId"), "id": g.get("radarrId")}
                movies.append(_movie(m, "Unwatched", g.get("lastAdded")))
            movies.sort(key=lambda x: x["when"] or "", reverse=True)

            data = {"upNext": up_next, "new": new_one, "dontForget": dont_forget, "airing": airing, "movies": movies,
                    "updated": _iso(now)}
            _watch_next_cache["data"] = data
            _watch_next_cache["at"] = now_ts
            return jsonify(data)

        # ── /api/episeerr/* aliases ───────────────────────────────────────────
        # The TV app routes Episeerr calls through $SYNC_SERVER_URL/api/episeerr/*.
        # xadarr-server proxies those to Episeerr's real endpoints; when Episeerr is
        # the sync server (Joe's setup) the app hits Episeerr directly at these paths.
        # Forward to the same Flask view functions the main app registers.
        alias_bp = Blueprint("xadarr_api_alias", __name__, url_prefix="/api")

        # The TV app builds camera/snapshot/clip URLs against $SYNC_SERVER_URL/api/cameras/*
        # directly (matching xadarr-server's own top-level route convention, not web_bp's
        # /xadarr/api/* prefix) — alias them the same way as the /episeerr/* routes above.
        @alias_bp.route("/cameras/list", methods=["GET"])
        def alias_cameras_list():
            return web_cameras_list()

        @alias_bp.route("/cameras/snapshot/<camera_name>", methods=["GET"])
        def alias_camera_snapshot(camera_name):
            return web_camera_snapshot(camera_name)

        @alias_bp.route("/cameras/events/<event_id>/thumb.jpg", methods=["GET"])
        def alias_camera_event_thumb(event_id):
            return web_camera_event_thumb(event_id)

        @alias_bp.route("/cameras/events/<event_id>/clip.mp4", methods=["GET"])
        def alias_camera_event_clip(event_id):
            return web_camera_event_clip(event_id)

        @alias_bp.route("/cameras/ws-token", methods=["GET"])
        def alias_cameras_ws_token():
            return web_cameras_ws_token()

        @alias_bp.route("/episeerr/pending", methods=["GET"])
        def alias_episeerr_pending():
            return get_pending()

        @alias_bp.route("/episeerr/recently-watched", methods=["GET"])
        def alias_episeerr_recently_watched():
            return get_recently_watched()

        # Quick Links is a generic Episeerr dashboard feature (settings_db.quick_links),
        # not Xadarr-specific — Joe already maintains Sonarr/Radarr/Prowlarr/Dispatcharr
        # entries there for his own dashboard, so Xadarr's mobile Bookmarks reuses them
        # instead of asking him to re-enter the same URLs a second time. manage_quick_links
        # lives in episeerr.py (main app), so look it up dynamically like api_rules_list
        # below rather than importing it directly, to avoid a circular import.
        @alias_bp.route("/episeerr/quick-links", methods=["GET"])
        def alias_episeerr_quick_links():
            import flask
            fn = flask.current_app.view_functions.get("manage_quick_links")
            if fn:
                return fn()
            return jsonify({"status": "error", "links": []}), 500

        @alias_bp.route("/episeerr/rules", methods=["GET"])
        def alias_episeerr_rules():
            import flask
            fn = flask.current_app.view_functions.get("api_rules_list")
            if fn:
                return fn()
            # Fallback: build the expected {"rules": [...]} format inline
            try:
                from episeerr import load_config
                config = load_config()
                rules = config.get("rules", {})
                rules_list = [
                    {
                        "name": k,
                        "display_name": k.replace("_", " ").title(),
                        "series_count": len(v.get("series", {})),
                    }
                    for k, v in sorted(rules.items())
                ]
                return jsonify({"rules": rules_list})
            except Exception:
                return jsonify({"rules": []})

        @alias_bp.route("/episeerr/assign", methods=["POST"])
        def alias_episeerr_assign():
            import flask
            fn = flask.current_app.view_functions.get("api_assign_pending_rule")
            if fn:
                return fn()
            return jsonify({"success": False, "error": "assign endpoint unavailable"}), 503

        @alias_bp.route("/episeerr/assign-series", methods=["POST"])
        def alias_episeerr_assign_series():
            """Direct rule assignment for an already-tracked series (library
            browser), bypassing the pending-request requirement of /assign."""
            import flask
            fn = flask.current_app.view_functions.get("api_assign_series_rule")
            if fn:
                return fn()
            return jsonify({"success": False, "error": "assign-series endpoint unavailable"}), 503

        @alias_bp.route("/sonarr/series-status", methods=["GET"])
        def alias_sonarr_series_status():
            return _sonarr_series_status()

        @alias_bp.route("/sonarr/episode-search", methods=["POST"])
        def alias_sonarr_episode_search():
            return _sonarr_episode_search()

        @alias_bp.route("/sonarr/episode-delete", methods=["POST"])
        def alias_sonarr_episode_delete():
            return _sonarr_episode_delete()

        @alias_bp.route("/sonarr/calendar", methods=["GET"])
        def alias_sonarr_calendar():
            return _sonarr_calendar()

        @alias_bp.route("/sonarr/guide-schedule", methods=["GET"])
        def alias_sonarr_guide_schedule():
            return _sonarr_guide_schedule()

        @alias_bp.route("/radarr/guide-schedule", methods=["GET"])
        def alias_radarr_guide_schedule():
            return _radarr_guide_schedule()

        @alias_bp.route("/watch-next", methods=["GET"])
        def alias_watch_next():
            return _watch_next()

        # ── Generic notifications (polled by NotificationPollManager at
        # {sync_server}/api/notify/recent — a top-level path, not nested under
        # /api/integration/xadarr, so these belong on alias_bp not bp) ─────────
        @alias_bp.route("/notify", methods=["POST"])
        def post_notify():
            data = request.get_json(force=True, silent=True) or {}
            title = str(data.get("title") or "").strip()
            if not title:
                return jsonify({"ok": False, "error": "title required"}), 400
            entry = _make_notification(
                source=str(data.get("source") or "Unknown").strip(),
                title=title,
                message=str(data.get("message") or "").strip() or None,
                notif_type=str(data.get("type") or "info").strip(),
            )
            _store_notification(entry)
            return jsonify({"ok": True, "id": entry["id"]})

        @alias_bp.route("/notify/recent", methods=["GET"])
        def get_notify_recent():
            limit = min(int(request.args.get("limit", 20)), 100)
            since = request.args.get("since", "")
            items = _load_json(_NOTIFICATIONS_FILE, [])
            if since:
                items = [n for n in items if n.get("timestamp", "") > since]
            return jsonify(items[:limit])

        return [bp, ui_bp, addon_bp, dc_bp, web_bp, arvio_bp, alias_bp]


# ── Module-level instance (auto-discovered by integrations/__init__.py) ───────

integration = XadarrIntegration()
