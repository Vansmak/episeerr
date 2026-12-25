"""
Dispatcharr Integration for Episeerr
─────────────────────────────────────
Provides:   Live IPTV stream monitoring — active channels, viewers, bitrate
Auth:       X-Api-Key header (set via Profile → API Key in Dispatcharr)
Widget:     Dashboard pill showing active stream count + per-stream detail rows
Webhooks:   Two events only — channel_start (or channel_started) and
            channel_stop (or channel_stopped).  Episeerr adds the stream
            immediately on start and removes it immediately on stop, so the
            widget always reflects exactly what is playing right now.
            A background API sync fires after each start to fill in details
            (bitrate, resolution, clients).  Falls back to a single API sync
            on widget load if webhooks are not configured.

Endpoints registered:
    POST /api/integration/dispatcharr/webhook         ← Dispatcharr posts events here
    GET  /api/integration/dispatcharr/widget          ← Dashboard fetches widget HTML
    GET  /api/integration/dispatcharr/status          ← Debug: raw state as JSON
    POST /api/integration/dispatcharr/sync            ← Force a full API re-sync
    GET  /api/integration/dispatcharr/streams/search  ← Search full raw provider catalog (Xadarr)

Dispatcharr setup:
    Connect → Integrations → Add Webhook
    URL: http://<episeerr>:5002/api/integration/dispatcharr/webhook
    Triggers: Channel Started, Channel Stopped  (only these two are needed)
"""

import re
import time
import queue
import json
import threading
import logging
import requests
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request, Response, stream_with_context
from integrations.base import ServiceIntegration

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
#  Module-level stream state  (webhook-driven, shared across requests)
# ══════════════════════════════════════════════════════════════════

_lock = threading.Lock()
_active_streams: Dict[str, Dict] = {}   # keyed by channel_id (UUID string)
_last_sync:      Optional[datetime] = None

_notif_lock   = threading.Lock()
_notif_queues: List = []

_groups_lock:      threading.Lock = threading.Lock()
_groups_cache:      Dict[int, str] = {}   # channel_group id -> name
_groups_cache_at:  Optional[datetime] = None
_GROUPS_CACHE_TTL  = timedelta(minutes=15)


def _broadcast_notification(event: str, data: dict) -> None:
    payload = "data: " + json.dumps({"event": event, **data}) + "\n\n"
    with _notif_lock:
        dead = []
        for q in _notif_queues:
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _notif_queues.remove(q)

# ══════════════════════════════════════════════════════════════════
#  Internal helpers
# ══════════════════════════════════════════════════════════════════

def _parse_ua(ua: str) -> str:
    """'TiviMate/5.2.0 (Android 11)' → 'TiviMate · Android'"""
    if not ua:
        return "Unknown"
    m = re.match(r'^([^/\s]+)(?:/[\d.]+)?\s*(?:\(([^)]+)\))?', ua)
    if m:
        app  = m.group(1).strip()
        plat = (m.group(2) or "").split(";")[0].strip()
        plat = re.sub(r"\s+[\d.]+$", "", plat).strip()
        return f"{app} · {plat}" if plat else app
    return ua[:40]


def _fmt_uptime(seconds) -> str:
    """Seconds → 'h:mm:ss' or 'm:ss'"""
    s = int(float(seconds or 0))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _normalize_channel(ch: dict, now: Optional[datetime] = None) -> dict:
    """Build a uniform stream dict from a /proxy/ts/status channel object."""
    if now is None:
        now = datetime.now(timezone.utc)
    clients = [
        {
            "id":    c.get("client_id", ""),
            "label": _parse_ua(c.get("user_agent", "")),
            "ip":    c.get("ip_address", ""),
            "since": c.get("connected_since", 0),
        }
        for c in ch.get("clients", [])
    ]
    return {
        "channel_id":   ch.get("channel_id", ""),
        "channel_name": ch.get("stream_name", "Unknown"),
        "state":        ch.get("state", "active"),   # active | error | reconnecting
        "clients":      clients,
        "client_count": ch.get("client_count", len(clients)),
        "uptime":       ch.get("uptime", 0),
        "avg_bitrate":  ch.get("avg_bitrate", ""),
        "resolution":   ch.get("resolution", ""),
        "video_codec":  ch.get("video_codec", ""),
        "source_fps":   ch.get("source_fps", 0),
        "recording":    False,
        "failover":     False,
        "started_at":   now,
        "last_seen":    now,   # updated on every API sync — used for staleness detection
    }


def _api_sync(url: str, api_key: str) -> bool:
    """Replace _active_streams with live data from /proxy/ts/status."""
    global _last_sync
    try:
        resp = requests.get(
            f"{url.rstrip('/')}/proxy/ts/status",
            headers={"X-Api-Key": api_key},
            timeout=5,
        )
        if not resp.ok:
            logger.warning(f"[Dispatcharr] status API returned {resp.status_code}")
            return False

        now = datetime.now(timezone.utc)
        with _lock:
            # Build fresh state from API, but preserve started_at timestamps
            # recorded when the webhook fired so live uptime stays accurate.
            existing_starts = {
                cid: s["started_at"]
                for cid, s in _active_streams.items()
                if s.get("started_at")
            }
            _active_streams.clear()
            for ch in resp.json().get("channels", []):
                cid  = ch.get("channel_id", "")
                norm = _normalize_channel(ch, now)
                if cid in existing_starts:
                    norm["started_at"] = existing_starts[cid]
                _active_streams[cid] = norm
            _last_sync = now
        return True

    except Exception as exc:
        logger.warning(f"[Dispatcharr] API sync failed: {exc}")
        return False


def _bg_sync(url: str, api_key: str, delay: float = 1.0):
    """Fire-and-forget: wait `delay` seconds then sync from the API."""
    def _run():
        time.sleep(delay)
        _api_sync(url, api_key)
    threading.Thread(target=_run, daemon=True, name="dispatcharr-sync").start()


def _group_names(url: str, api_key: str) -> Dict[int, str]:
    """Id -> name map for every Dispatcharr channel group, cached briefly."""
    global _groups_cache, _groups_cache_at
    now = datetime.now(timezone.utc)
    with _groups_lock:
        if _groups_cache and _groups_cache_at and (now - _groups_cache_at) < _GROUPS_CACHE_TTL:
            return dict(_groups_cache)
    try:
        resp = requests.get(
            f"{url.rstrip('/')}/api/channels/groups/",
            headers={"X-Api-Key": api_key},
            params={"page_size": 2000},
            timeout=8,
        )
        resp.raise_for_status()
        data = resp.json()
        rows = data if isinstance(data, list) else data.get("results", [])
        mapping = {row["id"]: row["name"] for row in rows if "id" in row and "name" in row}
        with _groups_lock:
            _groups_cache = mapping
            _groups_cache_at = now
        return mapping
    except Exception as exc:
        logger.warning(f"[Dispatcharr] group name fetch failed: {exc}")
        with _groups_lock:
            return dict(_groups_cache)


def _get_saved_config() -> Optional[Dict]:
    """Load dispatcharr config from settings_db (url, api_key, extras)."""
    try:
        from settings_db import get_service
        svc = get_service("dispatcharr")
        if not svc:
            return None
        return {
            "url":     svc.get("url", ""),
            "api_key": svc.get("api_key", ""),
            **svc.get("config", {}),   # includes callback_url, webhook_integration_id, etc.
        }
    except Exception as exc:
        logger.warning(f"[Dispatcharr] config load failed: {exc}")
        return None
def _run_maintenance():
    """Run Dispatcharr maintenance SQL after M3U refresh."""
    import subprocess
    try:
        result = subprocess.run(
            [
                "docker", "exec", "-i", "dispatcharr",
                "psql", "-U", "postgres", "-d", "dispatcharr"
            ],
            input=open("/home/joe/projects/episeerr_custom/scripts/dispatcharr/maintenance.sql").read(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode == 0:
            logger.info("[Dispatcharr] Maintenance script completed successfully")
            _notify_xadarr_iptv_refresh()
        else:
            logger.error(f"[Dispatcharr] Maintenance script failed: {result.stderr}")
    except Exception as exc:
        logger.error(f"[Dispatcharr] Maintenance script error: {exc}")


# ── Xadarr guide profile ─────────────────────────────────────────────────────
# Dispatcharr's full /output/epg carries every channel the provider sends (8,484 on 2026-12-15,
# ~60 MB), but the guide only shows a few hundred; the TVs spent about a minute downloading and
# parsing it on every wake. This keeps a Dispatcharr channel profile in step with Xadarr's hidden
# groups so the TVs can read /output/epg/xadarr-guide instead (only what they show). The M3U stays
# the full one, so group hide/unhide in the guide sidebar works exactly as before; unhiding a group
# re-enables its channels here on the same settings save, and the TV then refetches the EPG.
GUIDE_PROFILE_NAME = "xadarr-guide"
_guide_profile_loop_started = False
_guide_profile_lock = threading.Lock()


def _xadarr_hidden_groups() -> Optional[set]:
    """Groups hidden in every Xadarr profile (shown in any one = keep its listings). None if unknown."""
    try:
        from integrations.xadarr import _load_settings
        blob = _load_settings() or {}
    except Exception as exc:
        logger.warning(f"[Dispatcharr] guide profile: settings unreadable: {exc}")
        return None
    per_profile = [
        set(g.strip() for g in (p or {}).get("hiddenGroups") or [] if isinstance(g, str) and g.strip())
        for p in (blob.get("iptvByProfile") or {}).values()
        if isinstance(p, dict) and "hiddenGroups" in p
    ]
    if not per_profile:
        return None
    return set.intersection(*per_profile)


def sync_xadarr_guide_profile(reason: str = "") -> Optional[int]:
    """Enable exactly the channels in groups Xadarr shows. Returns how many memberships changed."""
    import subprocess
    hidden = _xadarr_hidden_groups()
    if hidden is None:
        return None
    tag = "$xg$"
    names = [n for n in hidden if tag not in n]
    values = ",".join(f"({tag}{n}{tag})" for n in names) or "(NULL)"
    sql = f"""
\\set ON_ERROR_STOP on
BEGIN;
INSERT INTO dispatcharr_channels_channelprofile(name)
  SELECT '{GUIDE_PROFILE_NAME}' WHERE NOT EXISTS
  (SELECT 1 FROM dispatcharr_channels_channelprofile WHERE name = '{GUIDE_PROFILE_NAME}');
CREATE TEMP TABLE xg_hidden(name text) ON COMMIT DROP;
INSERT INTO xg_hidden VALUES {values};
WITH up AS (
  INSERT INTO dispatcharr_channels_channelprofilemembership(enabled, channel_id, channel_profile_id)
  SELECT NOT EXISTS (SELECT 1 FROM xg_hidden h WHERE h.name = g.name), c.id, p.id
  FROM dispatcharr_channels_channel c
  LEFT JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  CROSS JOIN dispatcharr_channels_channelprofile p
  WHERE p.name = '{GUIDE_PROFILE_NAME}'
  ON CONFLICT (channel_profile_id, channel_id) DO UPDATE SET enabled = EXCLUDED.enabled
    WHERE dispatcharr_channels_channelprofilemembership.enabled IS DISTINCT FROM EXCLUDED.enabled
  RETURNING 1)
SELECT 'changed=' || count(*) FROM up;
COMMIT;
"""
    with _guide_profile_lock:
        try:
            result = subprocess.run(
                ["docker", "exec", "-i", "dispatcharr", "psql", "-U", "postgres", "-d", "dispatcharr", "-At"],
                input=sql, capture_output=True, text=True, timeout=60,
            )
        except Exception as exc:
            logger.error(f"[Dispatcharr] guide profile sync error: {exc}")
            return None
        if result.returncode != 0:
            logger.error(f"[Dispatcharr] guide profile sync failed: {result.stderr.strip()[:500]}")
            return None
        m = re.search(r"changed=(\d+)", result.stdout)
        changed = int(m.group(1)) if m else 0
        if changed:
            # /output/epg is served from a 5-minute Redis chunk cache that membership changes made
            # this way don't retire; advancing its generation is what Dispatcharr itself does.
            subprocess.run(["docker", "exec", "dispatcharr", "redis-cli", "incr", "epg_content_generation"],
                           capture_output=True, timeout=15)
        logger.info(f"[Dispatcharr] guide profile synced ({reason or 'manual'}): "
                    f"{len(hidden)} hidden groups, {changed} channel(s) changed")
        return changed


def sync_xadarr_guide_profile_async(reason: str = "", delay: float = 0.0) -> None:
    def _run():
        if delay:
            time.sleep(delay)
        sync_xadarr_guide_profile(reason)
    threading.Thread(target=_run, daemon=True, name="xadarr-guide-profile").start()


def _guide_profile_loop():
    # Channels the provider adds on a refresh have no membership yet (so no listings); the
    # m3u_refreshed webhook catches most, this catches the rest and runs once at startup.
    time.sleep(30)
    while True:
        try:
            sync_xadarr_guide_profile("periodic")
        except Exception as exc:
            logger.warning(f"[Dispatcharr] guide profile loop: {exc}")
        time.sleep(1800)


_IPTV_FLAG_PATH = "/app/config/iptv_refresh_flag.json"


def _dedupe_channel_numbers():
    """Give every Dispatcharr channel its own number (scripts/dispatcharr/dedupe_channel_numbers.sql)."""
    import subprocess
    try:
        r = subprocess.run(
            ["docker", "exec", "-i", "dispatcharr", "psql", "-U", "postgres", "-d", "dispatcharr", "-At"],
            input=open("/home/joe/projects/episeerr_custom/scripts/dispatcharr/dedupe_channel_numbers.sql").read(),
            capture_output=True, text=True, timeout=60,
        )
        moved = [l for l in r.stdout.splitlines() if l.startswith("UPDATE")]
        logger.info(f"[Dispatcharr] channel number dedupe: {moved[0] if moved else r.stderr.strip()[:200]}")
    except Exception as exc:
        logger.warning(f"[Dispatcharr] channel number dedupe failed: {exc}")


def bump_iptv_refresh_flag():
    """Record that Dispatcharr's lineup just changed. Xadarr TVs poll GET /api/iptv/refresh-flag
    every 15 min and reload their playlist when this moves (TvViewModel.startIptvRefreshFlagPoller).
    Without it they only reloaded once a day, so the NFL event channels ("NFL 01: Packers vs.
    Bears") showed yesterday's games (Joe, 2026-12-25)."""
    import json, time
    try:
        with open(_IPTV_FLAG_PATH, "w") as f:
            json.dump({"updated_at": int(time.time())}, f)
    except Exception as exc:
        logger.warning(f"[Dispatcharr] could not write IPTV refresh flag: {exc}")


def iptv_refresh_flag():
    import json
    try:
        with open(_IPTV_FLAG_PATH) as f:
            return json.load(f)
    except Exception:
        return {"updated_at": 0}


def _notify_xadarr_iptv_refresh():
    """Tell xadarr-server the playlist has been updated so Xadarr picks it up."""
    import os
    url = os.environ.get("XADARR_SERVER_URL", "http://localhost:7979")
    try:
        requests.post(f"{url}/notify/iptv-refresh", timeout=5)
        logger.info("[Dispatcharr] Notified xadarr-server of IPTV refresh")
    except Exception as exc:
        logger.debug(f"[Dispatcharr] Could not notify xadarr-server: {exc}")

# ══════════════════════════════════════════════════════════════════
#  Widget HTML renderer
# ══════════════════════════════════════════════════════════════════

def _render_widget() -> str:
    with _lock:
        streams = list(_active_streams.values())

    if not streams:
        return (
            '<div style="padding:10px 4px;">'
            '  <div class="d-flex align-items-center gap-2 text-muted" style="font-size:0.82rem;">'
            '    <i class="fas fa-satellite-dish" style="font-size:0.9rem;opacity:0.35;"></i>'
            '    <span style="opacity:0.55;">No active streams</span>'
            '  </div>'
            '</div>'
        )

    now_utc = datetime.now(timezone.utc)
    rows = []
    for s in streams:
        name    = s.get("channel_name", "Unknown")
        state   = s.get("state", "active")
        started = s.get("started_at")
        if started:
            uptime = _fmt_uptime((now_utc - started).total_seconds())
        else:
            uptime = _fmt_uptime(s.get("uptime", 0))
        bitrate = s.get("avg_bitrate", "")
        res     = s.get("resolution", "")
        clients = s.get("clients", [])
        count   = s.get("client_count", len(clients))
        rec     = s.get("recording", False)
        failover = s.get("failover", False)

        # Client label
        if count == 0:
            client_label = ""
        elif count == 1 and clients:
            client_label = clients[0].get("label", "")
        else:
            client_label = f"{count} viewers"

        # State indicator dot
        if state == "error":
            dot = '<span style="color:#dc3545;font-size:0.75rem;">⚠</span>'
        elif state == "reconnecting":
            dot = '<span style="color:#ffc107;font-size:0.5rem;">●</span>'
        else:
            dot = '<span style="color:#28a745;font-size:0.5rem;">●</span>'

        # Optional badges
        badges = ""
        if rec:
            badges += '<span class="badge ms-1" style="background:#dc3545;font-size:0.6rem;padding:2px 4px;">REC</span>'
        if failover:
            badges += '<span class="badge ms-1" style="background:#fd7e14;font-size:0.6rem;padding:2px 4px;">FAILOVER</span>'

        res_badge = (
            f'<span class="badge bg-secondary ms-1" style="font-size:0.6rem;padding:2px 5px;">{res}</span>'
            if res else ""
        )
        bitrate_span = (
            f'<span class="text-muted ms-1" style="font-size:0.7rem;white-space:nowrap;">{bitrate}</span>'
            if bitrate else ""
        )
        client_span = (
            f'<span class="text-muted text-truncate" style="font-size:0.72rem;max-width:140px;flex-shrink:1;">'
            f'{client_label}</span>'
            if client_label else ""
        )

        rows.append(
            f'<div class="d-flex align-items-center gap-2 py-1 px-2 mb-1 rounded"'
            f'     style="background:rgba(255,255,255,0.04);">'
            f'  {dot}'
            f'  <span class="fw-medium text-truncate" style="flex:1;font-size:0.82rem;">{name}</span>'
            f'  {badges}'
            f'  {client_span}'
            f'  {res_badge}'
            f'  {bitrate_span}'
            f'  <span class="text-muted ms-2"'
            f'        style="font-size:0.7rem;font-variant-numeric:tabular-nums;white-space:nowrap;">'
            f'    {uptime}</span>'
            f'</div>'
        )

    return f'<div style="padding:4px 0;">{"".join(rows)}</div>'


# ══════════════════════════════════════════════════════════════════
#  Integration class
# ══════════════════════════════════════════════════════════════════

class DispatcharrIntegration(ServiceIntegration):

    # ── Metadata ──────────────────────────────────────────────────

    @property
    def service_name(self) -> str:
        return "dispatcharr"

    @property
    def display_name(self) -> str:
        return "Dispatcharr"

    @property
    def description(self) -> str:
        return "Live IPTV stream monitoring — active channels, viewers, bitrate"

    @property
    def icon(self) -> str:
        # Dispatcharr serves its own logo; update to your instance URL if desired
        # e.g. 'http://192.168.1.x:9191/logo.png'
        return "https://cdn.jsdelivr.net/gh/walkxcode/dashboard-icons/png/dispatcharr.png"

    @property
    def category(self) -> str:
        return "dashboard"

    @property
    def default_port(self) -> int:
        return 9191

    # ── Setup fields ──────────────────────────────────────────────

    def get_setup_fields(self) -> Optional[List[Dict]]:
        return [
            {
                "name":        "url",
                "label":       "Dispatcharr URL",
                "type":        "text",
                "placeholder": "http://192.168.1.100:9191",
                "required":    True,
                "help_text":   "Base URL of your Dispatcharr instance",
            },
            {
                "name":        "api_key",
                "label":       "API Key",
                "type":        "text",
                "placeholder": "Your Dispatcharr API key",
                "required":    True,
                "help_text":   "Profile → API Key in Dispatcharr",
            },
            {
                "name":        "callback_url",
                "label":       "Webhook Callback URL",
                "type":        "text",
                "placeholder": "http://episeerr-host:5002/api/integration/dispatcharr/webhook",
                "required":    False,
                "help_text": (
                    "Episeerr URL that Dispatcharr will POST stream events to. "
                    "Must be reachable from Dispatcharr's host. "
                    "Leave blank to use poll-only mode (widget refreshes every 60 s)."
                ),
            },
        ]

    # ── Connection test ───────────────────────────────────────────

    def test_connection(self, url: str, api_key: str, **kwargs) -> Tuple[bool, str]:
        try:
            resp = requests.get(
                f"{url.rstrip('/')}/proxy/ts/status",
                headers={"X-Api-Key": api_key},
                timeout=5,
            )
            if resp.ok:
                count = resp.json().get("count", 0)
                noun  = "stream" if count == 1 else "streams"
                return True, f"Connected · {count} active {noun}"
            if resp.status_code == 401:
                return False, "Invalid API key — check Profile → API Key in Dispatcharr"
            if resp.status_code == 403:
                return False, "Forbidden — verify API key has sufficient permissions"
            return False, f"Unexpected HTTP {resp.status_code}"
        except requests.exceptions.ConnectionError:
            return False, "Cannot connect — verify URL and that Dispatcharr is running"
        except requests.exceptions.Timeout:
            return False, "Connection timed out"
        except Exception as exc:
            return False, str(exc)

    # ── Dashboard stats (pill data) ───────────────────────────────

    def get_dashboard_stats(self, url: str = None, api_key: str = None) -> Dict[str, Any]:
        # Bootstrap on first call: sync from API if we have no state yet
        if not _active_streams and _last_sync is None and url and api_key:
            _api_sync(url, api_key)
        with _lock:
            count = len(_active_streams)
        return {
            "configured":    True,
            "active_count":  count,
        }

    def get_dashboard_widget(self) -> Dict[str, Any]:
        return {
            "enabled": True,
            "pill": {
                "icon":       "fas fa-satellite-dish",
                "icon_color": "text-info",
                "template":   "{active_count} streaming",
                "fields":     ["active_count"],
            },
            "has_custom_widget": True,
        }

    # ── Post-save hook: auto-register webhook in Dispatcharr ──────

    def on_after_save(self, normalized_data: dict):
        """
        Called by episeerr after the user saves Dispatcharr config.
        Registers episeerr as a webhook integration in Dispatcharr and
        subscribes to all relevant stream events.  Falls back to poll-only
        mode if no callback_url was provided.
        """
        url         = (normalized_data.get("url") or "").rstrip("/")
        api_key     = normalized_data.get("api_key") or ""
        callback    = normalized_data.get("callback_url") or ""
        existing_id = normalized_data.get("webhook_integration_id")

        if not (url and api_key):
            return

        # Always do an initial sync so the pill shows current state immediately
        _bg_sync(url, api_key, delay=0.0)

        if not callback:
            logger.info("[Dispatcharr] No callback URL configured — poll-only mode")
            return

        # Register/update the webhook in a background thread so the save
        # response returns quickly to the user
        threading.Thread(
            target=self._register_webhook,
            args=(url, api_key, callback, existing_id, normalized_data),
            daemon=True,
            name="dispatcharr-webhook-register",
        ).start()

    def _register_webhook(
        self,
        url: str,
        api_key: str,
        callback: str,
        existing_id: Optional[int],
        original_config: dict,
    ):
        """Create or update the Dispatcharr webhook integration + event subscriptions."""
        headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}
        base    = url.rstrip("/")

        events_to_subscribe = ["channel_start", "channel_stop", "m3u_refreshed", "channel_failover"]

        try:
            integration_id = existing_id

            # Verify the existing registration is still valid
            if integration_id:
                check = requests.get(
                    f"{base}/api/connect/integrations/{integration_id}/",
                    headers=headers, timeout=5,
                )
                if not check.ok:
                    logger.info(f"[Dispatcharr] Stale webhook id={integration_id}, recreating")
                    integration_id = None

            # Create or update the integration record in Dispatcharr
            payload = {
                "name":    "Episeerr",
                "type":    "webhook",
                "config":  {"url": callback},
                "enabled": True,
            }

            if integration_id:
                resp = requests.patch(
                    f"{base}/api/connect/integrations/{integration_id}/",
                    json=payload, headers=headers, timeout=10,
                )
            else:
                resp = requests.post(
                    f"{base}/api/connect/integrations/",
                    json=payload, headers=headers, timeout=10,
                )

            if not resp.ok:
                logger.error(
                    f"[Dispatcharr] Webhook registration failed: "
                    f"{resp.status_code} {resp.text[:300]}"
                )
                return

            integration_id = resp.json().get("id")
            if not integration_id:
                logger.error("[Dispatcharr] No integration ID in response")
                return

            # Subscribe to each event individually
            ok_count = 0
            for event in events_to_subscribe:
                sub = requests.post(
                    f"{base}/api/connect/subscriptions/",
                    json={"event": event, "enabled": True, "integration": integration_id},
                    headers=headers, timeout=5,
                )
                if sub.ok:
                    ok_count += 1
                else:
                    logger.warning(
                        f"[Dispatcharr] Failed to subscribe to {event}: {sub.status_code}"
                    )

            logger.info(
                f"[Dispatcharr] Webhook registered (id={integration_id}, "
                f"{ok_count}/{len(events_to_subscribe)} events) → {callback}"
            )

            # Persist the webhook integration ID so future saves can update in-place
            try:
                from settings_db import get_service, save_service
                svc = get_service("dispatcharr") or {}
                new_config = {**original_config, "webhook_integration_id": integration_id}
                save_service(
                    service_type="dispatcharr",
                    name="default",
                    url=svc.get("url", url),
                    api_key=svc.get("api_key", api_key),
                    config=new_config,
                )
            except Exception as exc:
                logger.warning(f"[Dispatcharr] Could not persist webhook ID: {exc}")

        except Exception as exc:
            logger.error(f"[Dispatcharr] _register_webhook error: {exc}", exc_info=True)

    # ── Flask routes (self-contained blueprint) ───────────────────

    def create_blueprint(self) -> Blueprint:
        global _guide_profile_loop_started
        if not _guide_profile_loop_started:
            _guide_profile_loop_started = True
            threading.Thread(target=_guide_profile_loop, daemon=True, name="xadarr-guide-profile-loop").start()
        bp = Blueprint(
            "dispatcharr_integration", __name__,
            url_prefix="/api/integration/dispatcharr",
        )

        # ── Webhook receiver ──────────────────────────────────────
        @bp.route("/webhook", methods=["POST"])
        def webhook():
            """
            Receive channel_start / channel_stop events from Dispatcharr.

            In Dispatcharr: Connect → Integrations → Add Webhook
            URL:      http://<episeerr>:5002/api/integration/dispatcharr/webhook
            Triggers: Channel Started, Channel Stopped  (only these two needed)

            Accepts both naming variants Dispatcharr may use:
              channel_start / channel_started
              channel_stop  / channel_stopped
            """
            data  = request.get_json(silent=True) or {}
            event = data.get("event", "").lower()
            if not event:   # channel_start/stop have no payload template, so no "event" key
                event = ("channel_start" if "stream_url" in data
                         else "channel_stop" if "runtime" in data else "")
            cid   = (
                data.get("channel_id") or
                data.get("channelId") or
                ""
            )

            logger.debug(f"[Dispatcharr] event={event!r} channel_id={cid!r}")

            cfg     = _get_saved_config()
            api_url = cfg.get("url", "") if cfg else ""
            api_key = cfg.get("api_key", "") if cfg else ""

            if event in ("channel_start", "channel_started"):
                name = (
                    data.get("stream_name") or
                    data.get("channel_name") or
                    data.get("channelName") or
                    data.get("name") or
                    "Unknown"
                )
                now = datetime.now(timezone.utc)
                with _lock:
                    _active_streams[cid] = {
                        "channel_id":   cid,
                        "channel_name": name,
                        "state":        "active",
                        "clients":      [],
                        "client_count": 0,
                        "uptime":       0,
                        "avg_bitrate":  "",
                        "resolution":   "",
                        "video_codec":  "",
                        "source_fps":   0,
                        "recording":    False,
                        "failover":     False,
                        "started_at":   now,
                        "last_seen":    now,
                    }
                logger.info(f"[Dispatcharr] Stream started: {name!r} ({cid})")
                if api_url and api_key:
                    _bg_sync(api_url, api_key, delay=1.5)  # fill in details after stream stabilises
                try:   # commercial watch: learn this channel's logo while it's watched
                    from integrations.xadarr import breakwatch_learn_on_start
                    breakwatch_learn_on_start(cid, data.get("channel_name") or "", api_url, api_key)
                except Exception as _exc:
                    logger.debug(f"[Dispatcharr] breakwatch learn skipped: {_exc}")

            elif event in ("channel_stop", "channel_stopped"):
                with _lock:
                    removed = _active_streams.pop(cid, None)
                name = (removed or {}).get("channel_name", cid)
                logger.info(f"[Dispatcharr] Stream stopped: {name!r} ({cid})")

            elif event in ("channel_failover",):
                name = (
                    data.get("stream_name") or
                    data.get("channel_name") or
                    data.get("channelName") or
                    data.get("name") or
                    "Unknown"
                )
                with _lock:
                    if cid in _active_streams:
                        _active_streams[cid]["failover"] = True
                logger.info(f"[Dispatcharr] Failover on: {name!r} ({cid})")
                _broadcast_notification("channel_failover", {"channel_name": name, "channel_id": cid})
                try:
                    from integrations.xadarr import broadcast_episeerr_event, notify_xadarr_event
                    broadcast_episeerr_event({"event": "channel.failover", "title": name})
                    notify_xadarr_event("channel.failover", {"title": name})
                except Exception as _exc:
                    logger.debug(f"[Dispatcharr] Xadarr toast skipped: {_exc}")
                if api_url and api_key:
                    _bg_sync(api_url, api_key, delay=1.0)

            elif event in ("m3u_refresh", "m3u_refreshed"):
                # Disabled 2026-09-28: group curation moved entirely to Xadarr's hiddenGroups
                # (Joe: "MAKE SURE THE SCRIPT FOR MAIN[TENANCE] IS NO LONGER BEING TRIGGERED ON DP
                # REFRESHES"). Dispatcharr is now a straight passthrough for the one remaining
                # provider (Sanctum) -- no multi-provider merge, no whitelist, nothing this script
                # did is still needed. Left in place (not deleted) in case a future setup change
                # brings back multiple providers needing failover-stacking again.
                logger.info("[Dispatcharr] M3U refreshed — maintenance script disabled, skipping")
                _dedupe_channel_numbers()
                bump_iptv_refresh_flag()
                # New channels from the refresh need guide-profile memberships (else no listings).
                sync_xadarr_guide_profile_async("m3u refreshed", delay=20.0)
            else:
                logger.debug(f"[Dispatcharr] Ignored unhandled event: {event!r}")

            return jsonify({"status": "ok"}), 200

        # ── Notification SSE ──────────────────────────────────────
        @bp.route("/notification/events", methods=["GET"])
        def notification_events():
            q = queue.Queue(maxsize=10)
            with _notif_lock:
                _notif_queues.append(q)
            def generate():
                try:
                    while True:
                        try:
                            yield q.get(timeout=30)
                        except queue.Empty:
                            yield ": keepalive\n\n"
                finally:
                    with _notif_lock:
                        try:
                            _notif_queues.remove(q)
                        except ValueError:
                            pass
            return Response(
                stream_with_context(generate()),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        # ── Dashboard widget HTML ─────────────────────────────────
        @bp.route("/widget")
        def widget():
            """
            Return live-stream widget HTML injected into the dashboard.

            Staleness guard: if any stream's last_seen is older than 5 minutes
            (missed stop webhook — app crash, network drop, etc.), a synchronous
            API resync is done before rendering.  Streams the API no longer
            reports are dropped, so the widget always reflects reality.
            """
            cfg = _get_saved_config()
            api_url = cfg.get("url", "") if cfg else ""
            api_key = cfg.get("api_key", "") if cfg else ""

            now = datetime.now(timezone.utc)
            stale_cutoff = timedelta(minutes=5)

            with _lock:
                stream_count = len(_active_streams)
                stale = [
                    cid for cid, s in _active_streams.items()
                    if (now - s.get("last_seen", now)) > stale_cutoff
                ]

            if not _active_streams:
                # Empty after restart — bootstrap from API
                if api_url and api_key:
                    _api_sync(api_url, api_key)
            elif stale and api_url and api_key:
                # One or more streams haven't been confirmed in 5+ minutes.
                # Resync from the API; streams no longer active will be absent
                # from the response and thus dropped from _active_streams.
                logger.info(
                    f"[Dispatcharr] {len(stale)}/{stream_count} stream(s) stale "
                    f"(>5 min since last_seen) — resyncing from API"
                )
                _api_sync(api_url, api_key)

            with _lock:
                post_sync_count = len(_active_streams)

            if stale and post_sync_count < stream_count:
                logger.info(
                    f"[Dispatcharr] Staleness check cleared "
                    f"{stream_count - post_sync_count} ghost stream(s)"
                )

            return jsonify({"success": True, "html": _render_widget()})

        # ── Force re-sync ─────────────────────────────────────────
        @bp.route("/sync", methods=["POST"])
        def manual_sync():
            """Force a full state refresh from the Dispatcharr API."""
            cfg = _get_saved_config()
            if not cfg:
                return jsonify({"status": "error", "message": "Not configured"}), 400
            ok = _api_sync(cfg.get("url", ""), cfg.get("api_key", ""))
            with _lock:
                count = len(_active_streams)
            return jsonify({
                "status":       "ok" if ok else "error",
                "active_count": count,
            })

        # ── Manual playlist/EPG refresh, for Xadarr's guide screen ──
        # Kicks the same Celery tasks the scheduled provider syncs use — this
        # is a couch-triggered "my guide looks stale" button, not a config
        # change, so it fires every active M3U account plus every active EPG
        # source rather than needing Xadarr to know specific provider ids.
        # M3U refresh already fires the m3u_refreshed webhook back to this
        # same integration on completion, which is what runs maintenance.sql —
        # nothing else to trigger here for that part.
        @bp.route("/refresh", methods=["POST"])
        def manual_refresh():
            cfg = _get_saved_config()
            if not cfg:
                return jsonify({"status": "error", "message": "Not configured"}), 400
            base = (cfg.get("url") or "").rstrip("/")
            headers = {"X-Api-Key": cfg.get("api_key", ""), "Content-Type": "application/json"}
            results = {"m3u": False, "epg": []}
            try:
                r = requests.post(f"{base}/api/m3u/refresh/", headers=headers, timeout=10)
                results["m3u"] = r.ok
            except Exception as exc:
                logger.warning(f"[Dispatcharr] manual M3U refresh failed: {exc}")
            try:
                r = requests.get(
                    f"{base}/api/epg/sources/", headers=headers, timeout=10
                )
                sources = r.json() if r.ok else []
            except Exception as exc:
                logger.warning(f"[Dispatcharr] listing EPG sources failed: {exc}")
                sources = []
            for src in sources:
                if not src.get("is_active", True):
                    continue
                try:
                    r = requests.post(
                        f"{base}/api/epg/import/", headers=headers,
                        json={"id": src["id"]}, timeout=10,
                    )
                    results["epg"].append({"id": src["id"], "name": src.get("name"), "ok": r.ok})
                except Exception as exc:
                    logger.warning(f"[Dispatcharr] EPG refresh failed for source {src.get('id')}: {exc}")
                    results["epg"].append({"id": src.get("id"), "name": src.get("name"), "ok": False})
            ok = results["m3u"] or any(e["ok"] for e in results["epg"])
            return jsonify({"status": "ok" if ok else "error", **results})

        # ── Full raw-provider catalog search ───────────────────────
        @bp.route("/channels/search", methods=["GET"])
        def channels_search():
            """
            Voice ("play the Packers game"): search Dispatcharr's channels by name. Dispatcharr has
            the provider's current event names ("NFL 01: Packers vs. Bears"), unlike a TV's cached
            copy. Optional group= (exact, e.g. "Sports | NFL"). Returns {"results": [{name, number, group}]}, best first; tune a TV with
            POST <tv>:7979/api/remote/tune-channel {"name": "<number>"}.
            """
            q = (request.args.get("q") or "").strip()
            if len(q) < 2:
                return jsonify({"results": []})
            try:
                limit = max(1, min(int(request.args.get("limit", 10)), 50))
            except ValueError:
                limit = 10
            cfg = _get_saved_config()
            if not cfg or not cfg.get("url") or not cfg.get("api_key"):
                return jsonify({"error": "Dispatcharr not configured"}), 400
            url, api_key = cfg["url"], cfg["api_key"]
            # Every page, not just the first: "NFL" matches hundreds of channels and the event
            # channels sorted past the first 100 (assist session, 2026-12-25).
            rows = []
            next_url = f"{url.rstrip('/')}/api/channels/channels/"
            params = {"search": q, "page_size": 500}
            try:
                while next_url and len(rows) < 3000:
                    resp = requests.get(next_url, headers={"X-Api-Key": api_key}, params=params, timeout=12)
                    resp.raise_for_status()
                    body = resp.json()
                    if isinstance(body, list):
                        rows.extend(body)
                        break
                    rows.extend(body.get("results", []))
                    next_url, params = body.get("next"), None
            except Exception as exc:
                logger.warning(f"[Dispatcharr] channel search failed: {exc}")
                if not rows:
                    return jsonify({"error": "Dispatcharr search failed"}), 502
            groups = _group_names(url, api_key)
            want_group = (request.args.get("group") or "").strip().lower()

            def score(name: str, group: str) -> int:
                n, g = name.lower(), group.lower()
                sc = 0
                if g in ("sports | nfl", "sports | nba", "sports | mlb", "sports | nhl"):
                    sc += 50                       # the event channels Joe actually uses
                if "offline" in n or n.rstrip().endswith(":"):
                    sc -= 100                      # empty event slots
                if "backup" in n:
                    sc -= 60                       # "NFL RedZone (Backup)" loses to DIRECTV 703, the real one
                for bad in ("spanish", "espanol", "español", "deportes", " sd ", "low bw", "(uk)", "dazn", "replay", "multi"):
                    if bad in f" {n} " or bad in g:
                        sc -= 20
                return sc

            out = []
            for r in rows:
                name = (r.get("name") or "").strip()
                if not name:
                    continue
                num = r.get("channel_number")
                if isinstance(num, float) and num.is_integer():
                    num = int(num)
                group = groups.get(r.get("channel_group_id"), "")
                if want_group and group.lower() != want_group:
                    continue
                out.append({"name": name, "number": str(num) if num is not None else "", "group": group,
                            "_s": score(name, group)})
            out.sort(key=lambda x: -x["_s"])
            for o in out:
                o.pop("_s")
            return jsonify({"results": out[:limit]})

        @bp.route("/programs/now", methods=["GET"])
        def programs_now():
            """Channels whose guide listing matches right now, for voice "find a better channel for
            this game": the game is often only in the listing (NBC Denver), not the channel name.
            ?q=Bills Broncos (every word must match the title or subtitle), &limit=. Best first:
            real broadcasters, then team/event channels; talk shows, replays and foreign feeds last."""
            import re, subprocess
            words = [w for w in re.split(r"\s+", (request.args.get("q") or "").strip()) if len(w) >= 2][:6]
            if not words:
                return jsonify({"error": "q required"}), 400
            try:
                limit = max(1, min(int(request.args.get("limit", 10)), 50))
            except ValueError:
                limit = 10
            conds = " and ".join(
                f"(p.title || ' ' || coalesce(p.sub_title, '')) ilike '%' || :'w{i}' || '%'" for i in range(len(words)))
            sql = f"""select c.channel_number, c.name, coalesce(g.name, ''), p.title
                from epg_programdata p
                join epg_epgdata e on e.id = p.epg_id
                join dispatcharr_channels_channel c on c.epg_data_id = e.id
                left join dispatcharr_channels_channelgroup g on g.id = c.channel_group_id
                where now() between p.start_time and p.end_time and {conds}
                  and exists (select 1 from dispatcharr_channels_channelstream s where s.channel_id = c.id)
                limit 200;"""
            cmd = ["docker", "exec", "-i", "dispatcharr", "psql", "-U", "postgres", "-d", "dispatcharr",
                   "-At", "-F", "\t", "-v", "ON_ERROR_STOP=1"]
            for i, w in enumerate(words):
                cmd += ["-v", f"w{i}={w}"]
            try:
                r = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=20)
            except Exception as exc:
                return jsonify({"error": str(exc)}), 502
            if r.returncode != 0:
                return jsonify({"error": r.stderr.strip()[:300]}), 502

            def score(name, group, title, num):
                n, g, t = name.lower(), group.lower(), title.lower()
                sc = 0
                try:
                    if float(num) < 100:
                        sc += 80                   # Joe's own LA locals (2/4/5/7/9/11, OTA first): best picture
                except ValueError:
                    pass
                if g.startswith("us | local"):
                    sc += 20                       # another market's local (Netflix games air on the teams' locals)
                if re.search(r"\b(nbc|cbs|fox|abc|espn|espn2|abc|tnt|nfl network|prime)\b", n):
                    sc += 40
                if g.startswith("sports |") or "directv" in g or "locals" in g:
                    sc += 15
                for bad in ("gameday", "pregame", "postgame", "replay", "in-game", "sportsgrid", "(uk)", "dazn",
                            "spanish", "español", "rds", "tsn", "low bw", " sd"):
                    if bad in n or bad in t or bad in g:
                        sc -= 30
                return sc

            out = []
            for line in r.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 4:
                    continue
                num, name, group, title = parts[0], parts[1], parts[2], parts[3]
                try:
                    f = float(num)
                    num = str(int(f)) if f.is_integer() else num
                except ValueError:
                    pass
                out.append({"number": num, "name": name, "group": group, "program": title.strip(),
                            "_s": score(name, group, title, num)})
            out.sort(key=lambda x: -x["_s"])
            for o in out:
                o.pop("_s")
            return jsonify({"results": out[:limit]})

        @bp.route("/streams/search", methods=["GET"])
        def streams_search():
            """
            Search Dispatcharr's raw ingested stream catalog (every stream from
            every provider, including groups never mapped into the curated
            channel lineup) by name. Used by Xadarr's "search beyond my daily
            lineup" feature — the curated Channel list only has a few hundred
            entries, but the raw Stream table underneath has thousands across
            groups the maintenance script never touches.
            """
            q = (request.args.get("q") or "").strip()
            if len(q) < 2:
                return jsonify({"results": []})
            try:
                limit = max(1, min(int(request.args.get("limit", 40)), 100))
            except ValueError:
                limit = 40

            cfg = _get_saved_config()
            if not cfg or not cfg.get("url") or not cfg.get("api_key"):
                return jsonify({"error": "Dispatcharr not configured"}), 400
            url, api_key = cfg["url"], cfg["api_key"]

            try:
                resp = requests.get(
                    f"{url.rstrip('/')}/api/channels/streams/",
                    headers={"X-Api-Key": api_key},
                    # Over-fetch because the rows collapse below: with two providers carrying the
                    # same catalogue, a page of results is roughly half duplicates, so asking for
                    # exactly `limit` would return about half that many distinct channels.
                    params={"search": q, "page_size": min(limit * 3, 300)},
                    timeout=12,
                )
                resp.raise_for_status()
            except Exception as exc:
                logger.warning(f"[Dispatcharr] streams search failed: {exc}")
                return jsonify({"error": "Dispatcharr search failed"}), 502

            groups = _group_names(url, api_key)

            # Collapse the same channel carried by several providers into one result. Every
            # provider offering it is kept in `urls` so whatever pins it can stack them for
            # failover rather than binding to whichever copy happened to sort first.
            merged: dict = {}
            for row in resp.json().get("results", []):
                if not row.get("url"):
                    continue
                name = row.get("name", "")
                key = (row.get("tvg_id") or "").strip().lower() or name.strip().lower()
                entry = merged.get(key)
                if entry is None:
                    merged[key] = {
                        "id":      row.get("id"),
                        "name":    name,
                        "url":     row.get("url", ""),
                        "urls":    [row.get("url", "")],
                        "tvg_id":  row.get("tvg_id") or None,
                        "logo":    row.get("logo_url") or None,
                        "group":   groups.get(row.get("channel_group"), "Unknown"),
                        "sources": 1,
                    }
                else:
                    entry["sources"] += 1
                    if row.get("url") not in entry["urls"]:
                        entry["urls"].append(row.get("url"))
                    # A later row may carry artwork the first one lacked.
                    if not entry["logo"] and row.get("logo_url"):
                        entry["logo"] = row["logo_url"]
                if len(merged) >= limit:
                    break

            return jsonify({"results": list(merged.values())})

        # ── Debug status ──────────────────────────────────────────
        @bp.route("/status")
        def status():
            """Return raw active-stream state as JSON (for debugging)."""
            with _lock:
                streams = {
                    cid: {
                        **s,
                        "uptime_fmt": _fmt_uptime(s.get("uptime", 0)),
                        "started_at": (
                            s["started_at"].isoformat()
                            if s.get("started_at") else None
                        ),
                    }
                    for cid, s in _active_streams.items()
                }
            return jsonify({
                "active_count": len(streams),
                "last_sync":    _last_sync.isoformat() if _last_sync else None,
                "streams":      streams,
            })

        return bp


# Auto-discovery: episeerr scans for this module-level variable
integration = DispatcharrIntegration()
