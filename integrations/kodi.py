"""
Kodi Integration for Episeerr (episeerr#120)

Kodi has no outbound HTTP webhook - the only push mechanism it offers is a
persistent WebSocket/TCP JSON-RPC connection (the "control" port, 9090 by
default, separate from the HTTP webserver port) over which Kodi itself
sends server-side notifications to whoever's connected. That's what this
integration listens on for sequential-mode watch detection: one long-lived
connection per configured Kodi instance, reacting to `VideoLibrary.OnUpdate`
the instant Kodi sends it - no polling loop, no repeated "what changed"
queries.

Catalog tracking mode (episeerr#120) doesn't use that connection at all -
it asks Kodi's ordinary HTTP JSON-RPC endpoint for one show's current
watched state, live, only when a catalog-mode cleanup cycle actually runs.

Setup requirement (Kodi-side, one-time, same category as enabling a
webhook destination in any other app): Settings -> Services -> Control ->
"Allow remote control via HTTP" and "Allow remote control from applications
on other systems" both need to be on for the sockets this integration uses
to exist at all.
"""

import base64
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint

from episeerr_utils import http
from integrations.base import ServiceIntegration

logger = logging.getLogger(__name__)


def _kodi_rpc(config: Dict, method: str, params: Optional[Dict] = None, timeout: int = 10):
    """One-off HTTP JSON-RPC call against Kodi's webserver port. Returns the
    'result' payload, or None on any failure (best-effort, matches the other
    integrations' error-swallowing for non-critical lookups)."""
    url = (config.get('url') or '').rstrip('/')
    if not url:
        return None
    auth = None
    if config.get('username'):
        auth = (config.get('username'), config.get('password') or '')
    try:
        resp = http.post(
            f"{url}/jsonrpc",
            json={'jsonrpc': '2.0', 'method': method, 'params': params or {}, 'id': 1},
            auth=auth,
            timeout=timeout,
        )
        if not resp.ok:
            return None
        return resp.json().get('result')
    except Exception as e:
        logger.debug(f"Kodi RPC {method} failed: {e}")
        return None


def _find_tvshow_id(config: Dict, series_title: str) -> Optional[int]:
    result = _kodi_rpc(config, 'VideoLibrary.GetTVShows', {
        'filter': {'field': 'title', 'operator': 'is', 'value': series_title},
        'properties': ['title'],
    })
    shows = (result or {}).get('tvshows') or []
    if not shows:
        return None
    return shows[0].get('tvshowid')


class KodiIntegration(ServiceIntegration):
    """Kodi integration handler"""

    @property
    def service_name(self) -> str:
        return 'kodi'

    @property
    def display_name(self) -> str:
        return 'Kodi'

    @property
    def description(self) -> str:
        return 'Push-based watch detection (sequential) + live watched queries (catalog mode)'

    @property
    def icon(self) -> str:
        return 'https://cdn.jsdelivr.net/gh/walkxcode/dashboard-icons/png/kodi.png'

    @property
    def category(self) -> str:
        return 'media'

    @property
    def default_port(self) -> int:
        return 8080

    def __init__(self):
        self._listening = False
        self._listener_thread = None

    # ==========================================
    # Setup Fields
    # ==========================================

    def get_setup_fields(self) -> Optional[List[Dict]]:
        return [
            {
                'name': 'url',
                'label': 'Kodi URL',
                'type': 'text',
                'placeholder': 'http://192.168.1.50:8080',
                'required': True,
                'help_text': 'Kodi\'s HTTP webserver (Settings -> Services -> Control -> '
                             '"Allow remote control via HTTP" must be enabled)'
            },
            {
                'name': 'tcp_port',
                'label': 'Control Port',
                'type': 'number',
                'default': 9090,
                'help_text': 'Kodi\'s TCP/WebSocket control port, used for real-time watch '
                             'detection (not needed for catalog-mode shows, which only use '
                             'the HTTP port above). "Allow remote control from applications '
                             'on other systems" must also be enabled.'
            },
            {
                'name': 'username',
                'label': 'Username (optional)',
                'type': 'text',
                'required': False,
                'help_text': 'Only needed if Kodi\'s webserver has authentication enabled'
            },
            {
                'name': 'password',
                'label': 'Password (optional)',
                'type': 'password',
                'required': False,
            },
        ]

    def test_connection(self, url: str, api_key: str = None) -> Tuple[bool, str]:
        try:
            result = _kodi_rpc({'url': url}, 'Application.GetProperties', {'properties': ['version', 'name']})
            if result:
                v = result.get('version', {})
                return True, f"Connected to {result.get('name', 'Kodi')} v{v.get('major', '?')}.{v.get('minor', '?')}"
            return False, "Kodi did not respond - check the URL and that remote control is enabled"
        except Exception as e:
            return False, f"Error: {str(e)}"

    def get_dashboard_stats(self, url: str = None, api_key: str = None) -> Dict[str, Any]:
        return {'configured': True}

    def get_dashboard_widget(self) -> Optional[Dict]:
        return None

    def create_blueprint(self) -> Optional[Blueprint]:
        return None

    # ==========================================
    # Catalog mode (episeerr#120) - live, on-demand, no connection held open
    # ==========================================

    def get_catalog_watched_episodes(self, series_title: str, series_id=None) -> Dict[Tuple[int, int], float]:
        """Called by media_processor.run_catalog_cleanup(). Returns
        {(season, episode): watched_at_unix_ts} for this one show, asked
        fresh every time - no state kept here between calls."""
        from settings_db import get_service
        service = get_service('kodi', 'default')
        if not service or not service.get('url'):
            return {}
        config = service.get('config') or {}
        config['url'] = service['url']

        tvshow_id = _find_tvshow_id(config, series_title)
        if tvshow_id is None:
            return {}

        result = _kodi_rpc(config, 'VideoLibrary.GetEpisodes', {
            'tvshowid': tvshow_id,
            'properties': ['playcount', 'lastplayed', 'season', 'episode'],
        })
        episodes = (result or {}).get('episodes') or []

        watched = {}
        for ep in episodes:
            if not ep.get('playcount'):
                continue
            last_played = ep.get('lastplayed')  # "YYYY-MM-DD HH:MM:SS" local time, or ""
            watched_at = _parse_kodi_datetime(last_played) or time.time()
            watched[(ep.get('season'), ep.get('episode'))] = watched_at
        return watched

    # ==========================================
    # Sequential mode - persistent WebSocket listener
    # ==========================================

    def on_after_save(self, normalized_data: dict) -> None:
        """Called by save_service_config after writing to DB, and by the
        enable/disable toggle route (with {} on disable). Starts or stops
        the listener thread to match the saved config."""
        if normalized_data.get('url'):
            self.start_listener()
        else:
            self.stop_listener()

    def start_listener(self):
        if self._listening:
            return
        from settings_db import get_service
        config = get_service('kodi', 'default')
        if not config or not config.get('url'):
            logger.info("Kodi not configured - listener not started")
            return

        self._listening = True
        self._listener_thread = threading.Thread(
            target=self._listener_loop, daemon=True, name='kodi-listener'
        )
        self._listener_thread.start()
        logger.info("✅ Kodi watch-event listener started")

    def stop_listener(self):
        self._listening = False
        logger.info("Kodi watch-event listener stopped")

    def _listener_loop(self):
        try:
            import websocket  # websocket-client
        except ImportError:
            logger.error(
                "Kodi listener could not start: the 'websocket-client' package "
                "isn't installed. Sequential-mode Kodi watch detection needs it "
                "(see requirements.txt) - catalog-mode queries don't."
            )
            self._listening = False
            return

        backoff = 5
        while self._listening:
            from settings_db import get_service
            service = get_service('kodi', 'default')
            if not service or not service.get('url'):
                break
            config = service.get('config') or {}
            config['url'] = service.get('url')

            host = config['url'].split('://')[-1].split(':')[0].strip('/')
            tcp_port = config.get('tcp_port', 9090)
            ws_url = f"ws://{host}:{tcp_port}/jsonrpc"

            headers = []
            if config.get('username'):
                token = base64.b64encode(
                    f"{config['username']}:{config.get('password') or ''}".encode()
                ).decode()
                headers.append(f"Authorization: Basic {token}")

            try:
                ws = websocket.create_connection(ws_url, timeout=30, header=headers)
                logger.info(f"Kodi listener connected ({ws_url})")
                backoff = 5
                ws.settimeout(60)
                while self._listening:
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if raw:
                        self._handle_notification(raw, config)
            except Exception as e:
                if self._listening:
                    logger.warning(f"Kodi listener connection lost ({e}), retrying in {backoff}s")
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 300)
            finally:
                try:
                    ws.close()
                except Exception:
                    pass

    def _handle_notification(self, raw_message: str, config: Dict):
        """Verified against a real Kodi 21 instance (episeerr#120): the
        `VideoLibrary.OnUpdate` payload's `data.playcount` field is NOT
        reliably present. It's included when something external set
        playcount via the API (VideoLibrary.SetEpisodeDetails), but natural
        in-player watching fires the same notification with only
        `data.item` - no playcount at all. So this never trusts the push
        payload's playcount (when present or absent) and always asks Kodi
        directly for the episode's current playcount in
        _process_watched_episode instead."""
        try:
            msg = json.loads(raw_message)
        except Exception:
            return
        if msg.get('method') != 'VideoLibrary.OnUpdate':
            return
        data = (msg.get('params') or {}).get('data') or {}
        item = data.get('item') or {}
        if item.get('type') != 'episode':
            return
        episode_id = item.get('id')
        if episode_id is None:
            return
        try:
            self._process_watched_episode(episode_id, config)
        except Exception as e:
            logger.error(f"Error processing Kodi watch notification for episodeid {episode_id}: {e}")

    def _process_watched_episode(self, episode_id: int, config: Dict):
        ep_result = _kodi_rpc(config, 'VideoLibrary.GetEpisodeDetails', {
            'episodeid': episode_id,
            'properties': ['tvshowid', 'season', 'episode', 'playcount'],
        })
        episode_details = (ep_result or {}).get('episodedetails')
        if not episode_details:
            logger.warning(f"Kodi: could not resolve episode details for episodeid {episode_id}")
            return
        # The OnUpdate push that got us here can fire for reasons other than
        # "just became watched" (e.g. lastplayed/resume-point updates from
        # playback that didn't cross Kodi's own watched threshold - seen
        # directly: a full natural playthrough updated lastplayed but left
        # playcount at 0). Only proceed once Kodi itself actually considers
        # it watched, checked fresh here rather than trusted from the push.
        if not episode_details.get('playcount'):
            return

        show_result = _kodi_rpc(config, 'VideoLibrary.GetTVShowDetails', {
            'tvshowid': episode_details['tvshowid'],
            'properties': ['title', 'uniqueid'],
        })
        show_details = (show_result or {}).get('tvshowdetails')
        if not show_details:
            logger.warning(f"Kodi: could not resolve show details for tvshowid {episode_details['tvshowid']}")
            return

        series_title = show_details.get('title')
        tvdb_id = (show_details.get('uniqueid') or {}).get('tvdb')
        season = episode_details.get('season')
        episode = episode_details.get('episode')
        if not series_title or season is None or episode is None:
            return

        from media_processor import get_series_id, process_webhook_file
        series_id = get_series_id(series_title, thetvdb_id=tvdb_id)
        if not series_id:
            logger.warning(f"Kodi: no Sonarr series found for '{series_title}' - check the title matches Sonarr exactly")
            return

        from episeerr_utils import reconcile_series_drift
        from episeerr import load_config, save_config
        import os

        config_data = load_config()
        final_rule, modified = reconcile_series_drift(series_id, config_data)
        if modified:
            save_config(config_data)

        temp_dir = os.path.join(os.getcwd(), 'temp')
        os.makedirs(temp_dir, exist_ok=True)
        payload = {
            'server_title': series_title,
            'server_season_num': int(season),
            'server_ep_num': int(episode),
            'thetvdb_id': tvdb_id,
            'themoviedb_id': None,
            'sonarr_series_id': series_id,
            'rule': final_rule,
            'source': 'kodi',
            'user': None,
        }
        temp_file_path = os.path.join(temp_dir, f'data_from_server_{os.urandom(4).hex()}.json')
        with open(temp_file_path, 'w') as f:
            json.dump(payload, f)
        try:
            process_webhook_file(temp_file_path)
        finally:
            try:
                os.remove(temp_file_path)
            except OSError:
                pass


def _parse_kodi_datetime(value: Optional[str]) -> Optional[float]:
    """Kodi's lastplayed is local time 'YYYY-MM-DD HH:MM:SS', not UTC/ISO
    like Jellyfin/Plex - best-effort parse, falls back to None (caller then
    uses "now" instead) rather than guessing at the Kodi host's timezone."""
    if not value:
        return None
    try:
        import time as _time
        return _time.mktime(_time.strptime(value, '%Y-%m-%d %H:%M:%S'))
    except Exception:
        return None


integration = KodiIntegration()
