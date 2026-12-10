"""
Tautulli Integration for Episeerr
──────────────────────────────────
Provides:   Webhook receiver for Plex watch events, optional watch-history override
Auth:       API key via Tautulli Settings → Web Interface
Webhooks:   POST /api/integration/tautulli/webhook  (new)
            POST /webhook                            (legacy — still works)

Set up in Tautulli:
  Settings → Notification Agents → Webhook
  Trigger:  "Watched"
  URL:      http://<episeerr-host>:5002/api/integration/tautulli/webhook
"""

import os
import sys
import json
import requests
from episeerr_utils import http
import logging
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request
from integrations.base import ServiceIntegration

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════
#  Core watch-event processor (shared with legacy /webhook route)
# ══════════════════════════════════════════════════════════════════

def process_watch_event(data: dict) -> dict:
    """
    Handle a Tautulli webhook payload — "watched", or "playback start".

    A "playback start" event is not a watch: processing it as a full watched
    event would fire keep-window and finale-release cleanup on an episode
    someone just started playing, which is exactly the "episode you're
    mid-watch on gets deleted" bug (#62). It is not a no-op either — staging
    the next episode as soon as you start one is the feature #62 asked for.

    So playback start runs in prefetch-only mode: the get_count fetch runs,
    every completion-triggered step (keep-window deletion, finale release,
    sequential advance, series-ended unmonitor) is suppressed until the real
    watched event arrives. Held e1+-style series are the one exception — an
    activation episode releases its hold and processes fully, since that hold
    is designed to release on playback start rather than completion.

    This lives here (not in a route handler) so it applies to every caller,
    including the legacy /webhook backward-compatibility route in webhooks.py,
    which delegates straight to this function.

    Extracts series/episode identifiers, performs Sonarr tag-sync and
    drift correction, then spawns media_processor.py to process the
    next-episode logic.

    Returns {'status': 'success'} or {'status': 'error', 'message': str}.
    Called by both the integration webhook route and the legacy /webhook
    backward-compatibility route in episeerr.py.
    """
    try:
        notification_type = (data.get('notification_type') or '').strip().lower()
        prefetch_only = False

        if notification_type == 'playback start':
            ps_series_title  = (data.get('plex_title') or data.get('server_title') or '').strip()
            ps_season_number = data.get('plex_season_num') or data.get('server_season_num')
            ps_episode_number = data.get('plex_ep_num') or data.get('server_ep_num')

            if not (ps_series_title and ps_season_number and ps_episode_number):
                logger.info("[Tautulli] Playback start received — missing episode data")
                return {'status': 'success', 'message': 'Playback start noted'}

            from media_processor import is_held_activation_episode
            is_activation, _ = is_held_activation_episode(
                ps_series_title, int(ps_season_number), int(ps_episode_number)
            )
            if is_activation:
                logger.info(
                    f"[Tautulli] Held activation: {ps_series_title} "
                    f"S{ps_season_number}E{ps_episode_number} — releasing hold on play start"
                )
                # Full processing — the hold is designed to release on playback
                # start, same as a watched event.
            else:
                prefetch_only = True
                logger.info(
                    f"[Tautulli] Playback start: {ps_series_title} "
                    f"S{ps_season_number}E{ps_episode_number} — prefetch only "
                    f"(cleanup deferred to watched event)"
                )

        # {show_name} is TV-only in Tautulli; movies send it empty — fall back to {title}
        series_title   = (data.get('plex_title') or data.get('plex_movie_title') or
                          data.get('server_title') or 'Unknown')
        season_number  = data.get('plex_season_num') or data.get('server_season_num')
        episode_number = data.get('plex_ep_num')   or data.get('server_ep_num')
        thetvdb_id     = data.get('thetvdb_id')
        themoviedb_id  = data.get('themoviedb_id')

        # Movie detection: explicit media_type field (v3.8+) or absent season/episode
        # Tautulli sends "0" for movies (not empty), so treat 0/"0" as absent
        def _absent(val):
            return not val or str(val).strip() in ('0', '')

        media_type_field = (data.get('media_type') or '').strip().lower()
        is_movie = (media_type_field == 'movie') or (_absent(season_number) and _absent(episode_number))

        if is_movie:
            # A movie has no "next episode" to stage, so prefetch-only has
            # nothing to do — and recording it watched on playback start would
            # be wrong. Wait for the watched event.
            if prefetch_only:
                logger.info(
                    f"[Tautulli] Playback start for movie '{series_title}' — "
                    f"ignored (nothing to prefetch)"
                )
                return {'status': 'success', 'message': 'Playback start noted'}

            logger.info(f"[Tautulli] Movie watched: '{series_title}' (tmdb={themoviedb_id or 'unknown'})")
            if themoviedb_id:
                try:
                    from movie_processor import record_movie_watched
                    record_movie_watched(str(themoviedb_id), series_title)
                except Exception as e:
                    logger.warning(f"[Tautulli] record_movie_watched error: {e}")
                try:
                    from integrations.plex import PlexIntegration
                    PlexIntegration().mark_item_watched(str(themoviedb_id), 'movie')
                except Exception as e:
                    logger.warning(f"[Tautulli] Could not mark movie watched in watchlist: {e}")
            else:
                logger.warning(
                    f"[Tautulli] Movie '{series_title}' has no TMDB ID — watch not recorded. "
                    "Add {themoviedb_id} to your Tautulli template."
                )
            return {'status': 'success'}

        from media_processor import get_series_id
        series_id = get_series_id(series_title, thetvdb_id, themoviedb_id)
        final_rule = None

        if not series_id:
            logger.warning(f"[Tautulli] Cannot find Sonarr ID for '{series_title}'")
        else:
            from episeerr import load_config, save_config
            from episeerr_utils import reconcile_series_drift
            config = load_config()
            final_rule, modified = reconcile_series_drift(series_id, config)
            if modified:
                save_config(config)

        # Write temp file + spawn media_processor
        temp_dir = os.path.join(os.getcwd(), 'temp')
        os.makedirs(temp_dir, exist_ok=True)

        payload = {
            "server_title":    series_title,
            "server_season_num": season_number,
            "server_ep_num":   episode_number,
            "thetvdb_id":      thetvdb_id,
            "themoviedb_id":   themoviedb_id,
            "sonarr_series_id": series_id,
            "rule":            final_rule,
            "source":          "tautulli",
            "prefetch_only":   prefetch_only,
        }

        temp_path = os.path.join(temp_dir, f'data_from_server_{os.urandom(4).hex()}.json')
        with open(temp_path, 'w') as fh:
            json.dump(payload, fh)

        result = subprocess.run(
            [sys.executable, os.path.join(os.getcwd(), "media_processor.py"), temp_path],
            capture_output=True,
            text=True,
        )

        try:
            os.remove(temp_path)
        except OSError:
            pass

        if result.returncode != 0:
            logger.error(
                f"[Tautulli] media_processor failed (rc={result.returncode}): {result.stderr}"
            )
        else:
            action = "Prefetched for" if prefetch_only else "Processed"
            logger.info(f"[Tautulli] {action} {series_title} S{season_number}E{episode_number}")

        # Update Plex Watchlist watched status for TV — not on playback start,
        # the episode hasn't been watched yet.
        if themoviedb_id and not prefetch_only:
            try:
                from integrations.plex import PlexIntegration
                PlexIntegration().mark_item_watched(str(themoviedb_id), 'tv')
            except Exception as e:
                logger.debug(f"[Tautulli] Could not update watchlist watched status: {e}")

        return {'status': 'success'}

    except Exception as exc:
        logger.error(f"[Tautulli] process_watch_event error: {exc}", exc_info=True)
        return {'status': 'error', 'message': str(exc)}


def get_tautulli_watch_history(rating_key: str) -> Optional[Dict]:
    """
    Query Tautulli for the most recent watch timestamp for a given Plex rating_key.
    Returns {'last_watched': <unix timestamp>} or None.
    """
    try:
        from settings_db import get_service
        svc = get_service('tautulli', 'default')
        if not svc:
            return None
        url     = svc.get('url', '').rstrip('/')
        api_key = svc.get('api_key', '')
        if not url or not api_key:
            return None

        resp = http.get(
            f"{url}/api/v2",
            params={'apikey': api_key, 'cmd': 'get_item_user_stats', 'rating_key': rating_key},
            timeout=10,
        )
        if resp.ok:
            entries = resp.json().get('response', {}).get('data', [])
            if entries:
                last_watched = max((e.get('last_watched', 0) for e in entries), default=0)
                return {'last_watched': last_watched}
    except Exception as exc:
        logger.warning(f"[Tautulli] get_tautulli_watch_history error: {exc}")
    return None


# ══════════════════════════════════════════════════════════════════
#  Integration class
# ══════════════════════════════════════════════════════════════════

class TautulliIntegration(ServiceIntegration):

    # ── Metadata ──────────────────────────────────────────────────

    @property
    def service_name(self) -> str:
        return 'tautulli'

    @property
    def display_name(self) -> str:
        return 'Tautulli'

    @property
    def description(self) -> str:
        return 'Plex analytics — episode-watch webhooks and optional watch-history override'

    @property
    def icon(self) -> str:
        return 'https://cdn.jsdelivr.net/gh/walkxcode/dashboard-icons/png/tautulli.png'

    @property
    def category(self) -> str:
        return 'media'

    @property
    def default_port(self) -> int:
        return 8181

    # ── Setup fields ──────────────────────────────────────────────

    def get_setup_fields(self) -> Optional[List[Dict]]:
        return [
            {
                'name':        'url',
                'label':       'Tautulli URL',
                'type':        'text',
                'placeholder': 'http://192.168.1.100:8181',
                'required':    True,
                'help_text':   'Base URL of your Tautulli instance',
            },
            {
                'name':        'api_key',
                'label':       'API Key',
                'type':        'text',
                'placeholder': 'Your Tautulli API key',
                'required':    True,
                'help_text':   'Settings → Web Interface → API Key',
            },
        ]

    def get_custom_setup_html(self, saved_values: dict = None) -> str:
        saved_values  = saved_values or {}
        override      = saved_values.get('override_plex', False)
        override_chk  = 'checked' if override else ''

        return f'''
        <div style="border-top:1px solid rgba(255,255,255,0.1);margin-top:16px;padding-top:16px;">
            <h6 class="mb-3">
                <i class="fas fa-exchange-alt text-warning me-2"></i>Watch History Source
            </h6>
            <div class="form-check form-switch mb-2">
                <input type="checkbox" class="form-check-input" id="tautulli-override_plex"
                       name="tautulli-override_plex" {override_chk}>
                <label class="form-check-label" for="tautulli-override_plex">
                    Use Tautulli for watch history instead of Plex
                </label>
            </div>
            <small class="text-muted d-block mb-4">
                When enabled, Tautulli is queried for all watch-date lookups (cleanup, dormant
                detection, grace periods) instead of the Plex API.  Useful if you prefer
                Tautulli&rsquo;s richer history while still using Plex direct webhooks.
            </small>

            <hr style="border-color:rgba(255,255,255,0.08);">
            <h6 class="mb-2" style="font-size:13px;">
                <i class="fas fa-info-circle text-info me-2"></i>Webhook Setup
            </h6>
            <p class="text-muted mb-0" style="font-size:12px;">
                In Tautulli: <strong>Settings → Notification Agents → Webhook</strong><br>
                Trigger: <em>Watched</em> &nbsp;·&nbsp; URL: <code>/api/integration/tautulli/webhook</code><br>
                <strong class="text-success">Leave Conditions blank</strong> — no media type filter needed.<br>
                <span class="text-warning">Important:</span> The <code>media_type</code> field is required for reliable movie detection.
                Also set <strong>TV Episode Watched Percent</strong> (Settings → General) to your preferred threshold (e.g. 80%).<br>
                <span class="text-warning">Note:</span> If using Plex native webhook for watch detection, do <strong>not</strong> also enable this Tautulli watched webhook — choose one source only.
            </p>
            <pre class="mt-2 mb-0 p-2 rounded" style="background:#1a1a2e;font-size:11px;">{{\n  "plex_title": "{{show_name}}",\n  "plex_movie_title": "{{title}}",\n  "plex_season_num": "{{season_num}}",\n  "plex_ep_num": "{{episode_num}}",\n  "thetvdb_id": "{{thetvdb_id}}",\n  "themoviedb_id": "{{themoviedb_id}}",\n  "media_type": "{{media_type}}"\n}}</pre>
            <small class="text-muted d-block mt-1">The <code>media_type</code> field routes movies to movie rule processing and episodes to series rule processing.</small>
        </div>
        '''

    def preprocess_save_data(self, normalized_data: dict) -> None:
        """Normalise override_plex to a proper bool."""
        val = normalized_data.get('override_plex', False)
        if isinstance(val, str):
            normalized_data['override_plex'] = val.lower() in ('true', '1', 'on', 'yes')
        else:
            normalized_data['override_plex'] = bool(val)

    # ── Connection test ───────────────────────────────────────────

    def test_connection(self, url: str, api_key: str, **kwargs) -> Tuple[bool, str]:
        try:
            resp = http.get(
                f"{url.rstrip('/')}/api/v2",
                params={'apikey': api_key, 'cmd': 'get_server_info'},
                timeout=10,
            )
            if resp.ok:
                info   = resp.json().get('response', {}).get('data', {})
                server = info.get('pms_name', 'Plex')
                return True, f"Connected to Tautulli (Plex: {server})"
            if resp.status_code == 401:
                return False, "Invalid API key"
            return False, f"HTTP {resp.status_code}"
        except requests.exceptions.ConnectionError:
            return False, "Cannot connect — verify URL and that Tautulli is running"
        except requests.exceptions.Timeout:
            return False, "Connection timed out"
        except Exception as exc:
            return False, str(exc)

    # ── Dashboard ─────────────────────────────────────────────────

    def get_dashboard_stats(self, url: str = None, api_key: str = None) -> Dict[str, Any]:
        return {'configured': True}

    def get_dashboard_widget(self) -> Optional[Dict]:
        return None  # Tautulli has no dashboard widget

    # ── Flask blueprint ───────────────────────────────────────────

    def create_blueprint(self) -> Blueprint:
        bp = Blueprint(
            'tautulli_integration', __name__,
            url_prefix='/api/integration/tautulli',
        )

        @bp.route('/webhook', methods=['POST'])
        def tautulli_webhook():
            """
            Receive Tautulli webhook events and trigger episode processing.

            Configure in Tautulli:
              Settings → Notification Agents → Webhook
              Trigger: Watched  (primary)
              Trigger: Playback Start  (optional — stages the next episode
                                        as soon as you start watching, and
                                        enables held activation)
              URL: http://<episeerr-host>:5002/api/integration/tautulli/webhook

            For playback start support, add a hardcoded literal
            "notification_type": "playback start" (no curly braces) to the
            Playback Start agent's JSON template — Tautulli has no
            {notification_type} placeholder, so a template using braces
            there sends back the literal unsubstituted text and this guard
            never fires. Leave the field out of the Watched agent's template.

            Playback start runs prefetch-only: get-count applies, but every
            completion-triggered step (keep-window deletion, finale release,
            sequential advance, series-ended unmonitor) waits for the Watched
            event, so nothing is deleted mid-episode.
            """
            logger.info("[Tautulli] Webhook received")
            data = request.get_json(silent=True) or {}
            if not data:
                return jsonify({'status': 'error', 'message': 'No data received'}), 400

            # process_watch_event() applies the playback-start / held-activation
            # guard itself, so every notification_type is safe to hand it directly.
            result      = process_watch_event(data)
            status_code = 200 if result['status'] == 'success' else 500
            return jsonify(result), status_code

        return bp


# Auto-discovery
integration = TautulliIntegration()
