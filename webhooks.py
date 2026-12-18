"""
Sonarr and legacy Tautulli webhook handlers.

Extracted from episeerr.py to keep the main module manageable.
Circular-import risk: load_config / save_config / get_external_ids / search_tv_shows
live in episeerr.py, so they are imported inside each function rather than at the
top of the module (same pattern used by integrations/tautulli.py etc.).
"""

import os
import sys
import json
import time
import subprocess

from flask import Blueprint, request, jsonify, current_app

import episeerr_utils
import sonarr_utils
from episeerr_utils import http
from settings_db import add_pending_request

# Same value as episeerr.py:81
REQUESTS_DIR = os.path.join(os.getcwd(), 'data', 'pending_requests')

sonarr_webhooks_bp = Blueprint('sonarr_webhooks', __name__)
radarr_webhooks_bp = Blueprint('radarr_webhooks', __name__)


# ============================================================================
# SONARR WEBHOOK
# ============================================================================

@sonarr_webhooks_bp.route('/sonarr-webhook', methods=['POST'])
def process_sonarr_webhook():
    """Handle incoming Sonarr webhooks for series additions with enhanced tag-based assignment."""
    current_app.logger.info("Received Sonarr webhook")

    try:
        json_data = request.json

        event_type = json_data.get('eventType')
        current_app.logger.info(f"Sonarr webhook event type: {event_type}")

        if event_type == 'Grab':
            return handle_episode_grab(json_data)

        if event_type == 'Download':
            return handle_episode_download(json_data)

        # Everything below assumes a fresh series add (tag detection, unmonitor,
        # apply_initial_rule_selection starting from Season 1) - it must never run
        # for an existing, already-tracked series. The README tells users to enable
        # only "On Series Add"/"On Grab" on this webhook connection, but nothing
        # enforced that: any other enabled trigger (e.g. "On Rename") on an existing
        # rule-tagged series would fall through here and get silently reprocessed
        # from Season 1, wiping out whatever season it had actually progressed to
        # (episeerr#100). Explicit gate instead of trusting Sonarr-side config.
        if event_type != 'SeriesAdd':
            current_app.logger.info(f"Ignoring Sonarr webhook event type '{event_type}' - only SeriesAdd/Grab/Download are processed")
            return jsonify({"status": "success", "message": f"Event type '{event_type}' not processed"}), 200

        series = json_data.get('series', {})
        series_id = series.get('id')
        tvdb_id = series.get('tvdbId')
        tmdb_id = series.get('tmdbId')
        series_title = series.get('title')

        current_app.logger.info(f"Processing series addition: {series_title} (ID: {series_id}, TVDB: {tvdb_id})")

        # Sonarr connection setup
        sonarr_preferences = sonarr_utils.load_preferences()
        headers = {
            'X-Api-Key': sonarr_preferences['SONARR_API_KEY'],
            'Content-Type': 'application/json'
        }
        SONARR_URL = sonarr_preferences['SONARR_URL']

        # ────────────────────────────────────────────────────────────────
        # Jellyseerr request cleanup (moved up)
        # ────────────────────────────────────────────────────────────────
        jellyseerr_request_id = None
        jellyseerr_requested_seasons = None
        tvdb_id_str = str(tvdb_id) if tvdb_id else None

        if tvdb_id_str:
            request_file = os.path.join(REQUESTS_DIR, f"jellyseerr-{tvdb_id_str}.json")
            if os.path.exists(request_file):
                try:
                    with open(request_file, 'r') as f:
                        request_data = json.load(f)
                    jellyseerr_request_id = request_data.get('request_id')
                    jellyseerr_requested_seasons = request_data.get('requested_seasons')
                    current_app.logger.info(f"✓ Found Jellyseerr request file: {jellyseerr_request_id}")

                    os.remove(request_file)
                    current_app.logger.info(f"✓ Removed Jellyseerr request file")
                except Exception as e:
                    current_app.logger.error(f"Error processing Jellyseerr request file: {str(e)}")

        # Log this addition to the dashboard's activity feed regardless of source
        # (Jellyseerr, direct Sonarr add, Xadarr, Episeerr's own add flow, etc.) —
        # this webhook fires for any new series, not just Jellyseerr-originated ones.
        if series_title:
            try:
                from activity_storage import save_added_event
                if jellyseerr_request_id:
                    save_added_event(
                        title=series_title,
                        service='Jellyseerr/Overseerr',
                        media_type='tv',
                        requested_seasons=jellyseerr_requested_seasons,
                        series_id=series_id
                    )
                else:
                    save_added_event(
                        title=series_title,
                        service='Sonarr',
                        media_type='tv',
                        series_id=series_id
                    )
            except Exception as e:
                current_app.logger.error(f"Failed to log series addition to activity feed: {e}")

        # ────────────────────────────────────────────────────────────────
        # Enhanced tag detection - supports all rule tags
        # ────────────────────────────────────────────────────────────────
        tags_response = http.get(f"{SONARR_URL}/api/v3/tag", headers=headers)
        if not tags_response.ok:
            current_app.logger.error(f"Failed to get Sonarr tags: {tags_response.status_code}")
            return jsonify({"status": "error", "message": "Failed to get tags"}), 500

        tags = tags_response.json()
        tag_mapping = {tag['id']: tag['label'].lower() for tag in tags}

        series_tags = series.get('tags', [])
        current_app.logger.info(f"Series tags (IDs): {series_tags}")
        current_app.logger.info(f"Tag mapping: {tag_mapping}")

        # Tag resolution shared with reconcile.py's episeerr_delay sweep -
        # see episeerr_utils.resolve_rule_from_tags docstring.
        from episeerr import load_config
        config = load_config()
        assigned_rule, is_select_request = episeerr_utils.resolve_rule_from_tags(
            series_tags, tag_mapping, config
        )
        current_app.logger.info(f"Tag resolution: assigned_rule={assigned_rule}, is_select_request={is_select_request}")

        # ────────────────────────────────────────────────────────────────
        # No episeerr tag → auto-assign fallback
        # ────────────────────────────────────────────────────────────────
        current_app.logger.info(f"=== TAG DETECTION SUMMARY ===")
        current_app.logger.info(f"assigned_rule: {assigned_rule}")
        current_app.logger.info(f"is_select_request: {is_select_request}")
        if not assigned_rule and not is_select_request:
            import media_processor
            global_settings = media_processor.load_global_settings()
            current_app.logger.info(f"Auto-assign check: enabled={global_settings.get('auto_assign_new_series', False)}")

            if global_settings.get('auto_assign_new_series', False):
                if config is None:
                    from episeerr import load_config
                    config = load_config()
                default_rule_name = config.get('default_rule', 'default')

                if default_rule_name not in config['rules']:
                    return jsonify({"status": "error", "message": f"Default rule '{default_rule_name}' missing"}), 500

                series_id_str = str(series_id)
                target_rule = config['rules'][default_rule_name]
                target_rule.setdefault('series', {})
                series_dict = target_rule['series']

                if series_id_str not in series_dict:
                    from episeerr import save_config
                    series_dict[series_id_str] = {'activity_date': None}
                    save_config(config)
                    try:
                        episeerr_utils.sync_rule_tag_to_sonarr(series_id, default_rule_name)
                    except Exception as e:
                        current_app.logger.error(f"Auto-assign tag sync failed: {e}")
                    current_app.logger.info(f"Auto-assigned to default rule '{default_rule_name}'")

                # Set assigned_rule and continue to processing
                assigned_rule = default_rule_name
            else:
                # ONLY return if auto-assign is OFF
                current_app.logger.info("No episeerr tags + auto-assign off → no action")
                return jsonify({"status": "success", "message": "No processing needed"}), 200

        # ────────────────────────────────────────────────────────────────
        # We have action → unmonitor + cleanup tags + cancel downloads
        # ────────────────────────────────────────────────────────────────
        # Read Sonarr's own add choice before wiping it. "Future episodes" (or "None")
        # leaves every aired episode unmonitored; without this the rule below started
        # at S1E1 anyway (Line of Duty, 2026-12-16: added for the coming S7 after
        # watching S1-6 years ago, rule grabbed S1E1).
        future_only = None
        if not is_select_request and not jellyseerr_requested_seasons:
            future_only = episeerr_utils.detect_future_only_add(series_id, headers)
            if future_only:
                current_app.logger.info(
                    f"Sonarr added {series_title} with no aired episodes monitored - starting after "
                    f"S{future_only['last_season']}E{future_only['last_episode']}, not S1E1"
                )

        current_app.logger.info(f"Unmonitoring episodes for {series_title}")
        episeerr_utils.unmonitor_series(series_id, headers)

        # Remove ONLY episeerr_select/episeerr_default/episeerr_delay (keep rule tags)
        updated_tags = []
        removed = []
        had_delay_tag = False

        # Create reverse mapping for string labels
        reverse_tag_mapping = {label.lower(): tag_id for tag_id, label in tag_mapping.items()}

        for tag_item in series_tags:
            # Handle both integer IDs and string labels
            if isinstance(tag_item, int):
                tag_id = tag_item
                label = tag_mapping.get(tag_id, '').lower()
            elif isinstance(tag_item, str):
                label = tag_item.lower()
                tag_id = reverse_tag_mapping.get(label)
                if not tag_id:
                    current_app.logger.warning(f"Unknown tag label in removal: {tag_item}")
                    continue
            else:
                current_app.logger.warning(f"Unexpected tag type in removal: {tag_item}")
                continue

            if label in ['episeerr_select', 'episeerr_default', 'episeerr_delay']:
                removed.append(label)
                if label == 'episeerr_delay':
                    had_delay_tag = True
            else:
                # Keep this tag - use integer ID
                updated_tags.append(tag_id)

        if removed:
            # Get fresh series data from Sonarr
            series_resp = http.get(
                f"{SONARR_URL}/api/v3/series/{series_id}",
                headers=headers
            )

            if series_resp.ok:
                update_payload = series_resp.json()
                update_payload['tags'] = updated_tags

                resp = http.put(
                    f"{SONARR_URL}/api/v3/series",
                    headers=headers,
                    json=update_payload
                )

                if resp.ok:
                    current_app.logger.info(f"Removed control tag(s): {removed}")
                else:
                    current_app.logger.error(f"Tag removal failed: {resp.text}")
            else:
                current_app.logger.error(f"Failed to fetch series data: {series_resp.status_code}")

        try:
            episeerr_utils.check_and_cancel_unmonitored_downloads()
        except Exception as e:
            current_app.logger.error(f"Download cancel failed: {e}")

        # ────────────────────────────────────────────────────────────────
        # Branch: selection vs rule processing
        # ────────────────────────────────────────────────────────────────
        if is_select_request:
            current_app.logger.info(f"Processing {series_title} with episeerr_select tag - creating selection request")

            # Ensure we have a TMDB ID for the UI
            if not tmdb_id:
                try:
                    from episeerr import get_external_ids, search_tv_shows
                    external_ids = get_external_ids(tvdb_id, 'tv')
                    if external_ids and external_ids.get('tmdb_id'):
                        tmdb_id = external_ids['tmdb_id']
                    else:
                        search_results = search_tv_shows(series_title)
                        if search_results.get('results'):
                            tmdb_id = search_results['results'][0]['id']
                except Exception as e:
                    current_app.logger.error(f"Error finding TMDB ID: {str(e)}")

            # Create a selection request
            request_id = f"sonarr-select-{series_id}-{int(time.time())}"

            pending_request = {
                "id": request_id,
                "series_id": series_id,
                "title": series_title,
                "needs_season_selection": True,
                "tmdb_id": tmdb_id,
                "tvdb_id": tvdb_id,
                "source": "sonarr",
                "source_name": "Sonarr Episode Selection",
                "needs_attention": True,
                "jellyseerr_request_id": jellyseerr_request_id,
                "created_at": int(time.time())
            }

            add_pending_request(pending_request)
            current_app.logger.info(f"✓ Created episode selection request for {series_title}")

            try:
                from integrations.xadarr import fire_xadarr_webhook
                fire_xadarr_webhook("watchlist.requested", {
                    "title":   series_title,
                    "tmdb_id": tmdb_id,
                    "tvdb_id": tvdb_id,
                    "media_type": "show",
                })
            except Exception as e:
                current_app.logger.debug(f"[Xadarr] watchlist.requested webhook skipped: {e}")

            try:
                from notifications import send_notification
                send_notification(
                    "selection_pending",
                    series=series_title,
                    series_id=series_id
                )
            except Exception as e:
                current_app.logger.error(f"Failed to send selection pending notification: {e}")

            return jsonify({"status": "success", "message": "Selection request created"}), 200

        # ─── Rule processing ─────────────────────────────────────────────
        if config is None:
            from episeerr import load_config
            config = load_config()

        current_app.logger.info(f"Applying rule: {assigned_rule}")

        # Determine starting season
        starting_season = 1
        if jellyseerr_requested_seasons:
            try:
                seasons = [int(s.strip()) for s in str(jellyseerr_requested_seasons).split(',')]
                if seasons:
                    starting_season = min(seasons)
                    current_app.logger.info(f"✓ Using requested season {starting_season} from Jellyseerr")
            except Exception as e:
                current_app.logger.warning(f"Could not parse requested seasons: {e}")

        try:
            from integrations.xadarr import fire_xadarr_webhook
            fire_xadarr_webhook("rule.assigned", {
                "title":      series_title,
                "tmdb_id":    tmdb_id,
                "tvdb_id":    tvdb_id,
                "rule":       assigned_rule,
                "media_type": "show",
            })
        except Exception as e:
            current_app.logger.debug(f"[Xadarr] rule.assigned webhook skipped: {e}")

        # Tracking bookkeeping + rule execution - shared with reconcile.py's
        # episeerr_delay sweep (see episeerr_utils.apply_initial_rule_selection
        # docstring) so a missed webhook catches up to the exact same result,
        # not a second, possibly-drifted copy of this logic.
        try:
            episeerr_utils.apply_initial_rule_selection(
                series_id, series_title, assigned_rule, config, starting_season=starting_season,
                future_only=future_only,
            )
        except Exception as e:
            current_app.logger.error(f"Error executing rule: {str(e)}", exc_info=True)

        return jsonify({"status": "success", "message": "Processing completed"}), 200

    except Exception as e:
        current_app.logger.error(f"Error processing Sonarr webhook: {str(e)}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500


# ============================================================================
# GRAB HANDLER (called from process_sonarr_webhook, not a route)
# ============================================================================

def handle_episode_grab(json_data):
    """
    Handle episode grab:
    1. Mark series as cleaned (stops grace checking)
    2. Log download for dashboard
    3. Delete pending Discord notifications
    """
    try:
        series = json_data.get('series', {})
        series_id = series.get('id')
        series_title = series.get('title', 'Unknown')
        episodes = json_data.get('episodes', [])

        if not episodes:
            current_app.logger.warning(f"Grab webhook for {series_title} has no episodes")
            return jsonify({"status": "success", "message": "No episodes in grab"}), 200

        episode_info = episodes[0]
        season_num = episode_info.get('seasonNumber')
        episode_num = episode_info.get('episodeNumber')
        episode_id = episode_info.get('id')

        current_app.logger.info(f"✅ Episode grabbed: {series_title} S{season_num}E{episode_num}")

        # ──────────────────────────────────────────────────────
        # 1. MARK AS CLEANED (stops grace checking)
        # ──────────────────────────────────────────────────────
        from episeerr import load_config, save_config
        config = load_config()

        for rule_name, rule in config['rules'].items():
            if str(series_id) in rule.get('series', {}):
                series_data = rule['series'][str(series_id)]

                if isinstance(series_data, dict):
                    series_data['grace_cleaned'] = True
                    save_config(config)
                    current_app.logger.info(f"✓ Marked as cleaned in rule '{rule_name}'")
                break

        # ──────────────────────────────────────────────────────
        # 2. LOG DOWNLOAD FOR DASHBOARD (7-day rolling window)
        # ──────────────────────────────────────────────────────
        try:
            from datetime import datetime, timedelta

            download_event = {
                'series_title': series_title,
                'series_id': series_id,
                'season': season_num,
                'episode': episode_num,
                'episode_title': episode_info.get('title', ''),
                'timestamp': datetime.now().isoformat()
            }

            downloads_file = os.path.join(os.getcwd(), 'data', 'recent_downloads.json')
            os.makedirs(os.path.dirname(downloads_file), exist_ok=True)

            if os.path.exists(downloads_file):
                with open(downloads_file, 'r') as f:
                    downloads = json.load(f)
            else:
                downloads = []

            # Auto-cleanup: keep only last 7 days
            cutoff = datetime.now() - timedelta(days=7)
            downloads = [
                d for d in downloads
                if datetime.fromisoformat(d['timestamp']) > cutoff
            ]

            # Remove any existing entry for this episode before adding new one
            episode_key = (download_event['series_id'], download_event['season'], download_event['episode'])
            downloads = [
                d for d in downloads
                if (d['series_id'], d['season'], d['episode']) != episode_key
            ]

            # Add new download at the front
            downloads.insert(0, download_event)

            # Keep only 50 most recent (optional limit)
            downloads = downloads[:50]

            with open(downloads_file, 'w') as f:
                json.dump(downloads, f, indent=2)

            current_app.logger.info(f"📥 Logged download for dashboard: {series_title} S{season_num}E{episode_num}")

        except Exception as e:
            current_app.logger.error(f"Error logging download for dashboard: {e}")

        # ──────────────────────────────────────────────────────
        # 3. DELETE PENDING DISCORD NOTIFICATION
        # ──────────────────────────────────────────────────────
        try:
            from notification_storage import get_and_remove_notification
            from notifications import delete_discord_message

            message_id = get_and_remove_notification(episode_id)

            if message_id:
                current_app.logger.info(f"🗑️ Deleting pending search notification for episode {episode_id}")
                if delete_discord_message(message_id):
                    current_app.logger.info(f"✅ Successfully deleted notification message {message_id}")
                else:
                    current_app.logger.warning(f"⚠️ Failed to delete notification message {message_id}")
        except ImportError:
            # Notification modules not available, skip
            pass
        except Exception as e:
            current_app.logger.error(f"Error deleting notification: {e}")

        try:
            from integrations.xadarr import fire_xadarr_webhook
            fire_xadarr_webhook("episode.grabbed", {
                "title":         series_title,
                "episode_title": episode_info.get("title", ""),
                "season":        season_num,
                "episode":       episode_num,
                "media_type":    "show",
            })
        except Exception as e:
            current_app.logger.debug(f"[Xadarr] episode.grabbed webhook skipped: {e}")

        return jsonify({"status": "success", "message": "Grab processed"}), 200

    except Exception as e:
        current_app.logger.error(f"Error handling grab webhook: {str(e)}")
        import traceback
        current_app.logger.error(f"Traceback: {traceback.format_exc()}")
        return jsonify({"status": "error", "message": str(e)}), 500


# ============================================================================
# DOWNLOAD HANDLER (episode imported/ready)
# ============================================================================

def handle_episode_download(json_data):
    """Handle Sonarr Download event (episode file imported — episode is now ready)."""
    try:
        series = json_data.get('series', {})
        series_title = series.get('title', 'Unknown')
        episodes = json_data.get('episodes', [])

        if not episodes:
            return jsonify({"status": "success", "message": "No episodes in download event"}), 200

        episode_info = episodes[0]
        season_num = episode_info.get('seasonNumber')
        episode_num = episode_info.get('episodeNumber')

        current_app.logger.info(f"✅ Episode ready: {series_title} S{season_num}E{episode_num}")

        try:
            from integrations.xadarr import fire_xadarr_webhook
            fire_xadarr_webhook("episode.ready", {
                "title":         series_title,
                "episode_title": episode_info.get("title", ""),
                "season":        season_num,
                "episode":       episode_num,
                "media_type":    "show",
            })
        except Exception as e:
            current_app.logger.debug(f"[Xadarr] episode.ready webhook skipped: {e}")

        return jsonify({"status": "success", "message": "Download event processed"}), 200

    except Exception as e:
        current_app.logger.error(f"Error handling download webhook: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


# ============================================================================
# LEGACY TAUTULLI WEBHOOK
# ============================================================================

@sonarr_webhooks_bp.route('/webhook', methods=['POST'])
def handle_server_webhook():
    """
    Legacy Tautulli webhook endpoint — kept for backward compatibility.
    New installs should use /api/integration/tautulli/webhook instead.
    """
    current_app.logger.info("Received webhook on legacy /webhook route — delegating to Tautulli integration")
    data = request.get_json(silent=True) or {}
    if not data:
        return jsonify({'status': 'error', 'message': 'No data received'}), 400
    try:
        from integrations.tautulli import process_watch_event
        result = process_watch_event(data)
        return jsonify(result), 200 if result['status'] == 'success' else 500
    except Exception as exc:
        current_app.logger.error(f"Legacy /webhook delegation error: {exc}")
        # Fall through to the original inline logic as a safety net
    current_app.logger.info("Received webhook from Tautulli (fallback path)")
    data = request.json
    if not data:
        return jsonify({'status': 'error', 'message': 'No data received'}), 400

    try:
        # Extract identifiers (original)
        series_title = data.get('plex_title') or data.get('server_title') or 'Unknown'
        season_number = data.get('plex_season_num') or data.get('server_season_num')
        episode_number = data.get('plex_ep_num') or data.get('server_ep_num')
        thetvdb_id = data.get('thetvdb_id')
        themoviedb_id = data.get('themoviedb_id')

        # ─── Tag sync & drift correction BEFORE processing ───
        from media_processor import get_series_id
        from episeerr import load_config, save_config

        series_id = get_series_id(series_title, thetvdb_id, themoviedb_id)
        final_rule = None
        if not series_id:
            current_app.logger.warning(f"Could not find Sonarr series ID for '{series_title}'")
        else:
            config = load_config()
            final_rule, modified = episeerr_utils.reconcile_series_drift(series_id, config)
            if modified:
                save_config(config)

        # ─── Original temp file creation ───
        temp_dir = os.path.join(os.getcwd(), 'temp')
        os.makedirs(temp_dir, exist_ok=True)

        plex_data = {
            "server_title": series_title,
            "server_season_num": season_number,
            "server_ep_num": episode_number,
            "thetvdb_id": thetvdb_id,
            "themoviedb_id": themoviedb_id,
            "sonarr_series_id": series_id,
            "rule": final_rule
        }

        temp_file_path = os.path.join(temp_dir, 'data_from_server.json')
        with open(temp_file_path, 'w') as f:
            json.dump(plex_data, f)

        # ─── Original subprocess call ───
        result = subprocess.run(
            [sys.executable, os.path.join(os.getcwd(), "media_processor.py")],
            capture_output=True,
            text=True
        )

        if result.returncode != 0:
            current_app.logger.error(f"media_processor.py failed with return code {result.returncode}")
            if result.stderr:
                current_app.logger.error(f"Error output: {result.stderr}")
        else:
            current_app.logger.info("media_processor.py completed successfully")
            if result.stderr:
                current_app.logger.info(f"Processor output: {result.stderr}")

        current_app.logger.info("Webhook processing completed - activity tracked, next content processed")
        return jsonify({'status': 'success'}), 200

    except Exception as e:
        current_app.logger.error(f"Failed to process Tautulli webhook: {str(e)}")
        return jsonify({'status': 'error', 'message': str(e)}), 500


# ============================================================================
# RADARR WEBHOOK
# ============================================================================

@radarr_webhooks_bp.route('/radarr-webhook', methods=['POST'])
def process_radarr_webhook():
    """Handle Radarr webhooks — auto-tag newly-added movies with the default movie rule."""
    data = request.get_json(silent=True) or {}
    event_type = data.get('eventType', '')
    current_app.logger.info(f"Radarr webhook: {event_type}")

    if event_type == 'Test':
        return jsonify({'status': 'success', 'message': 'Radarr webhook connected to Episeerr'}), 200

    if event_type == 'MovieAdded':
        return _handle_movie_added(data)

    return jsonify({'status': 'success', 'message': f'Event {event_type} acknowledged'}), 200


def _handle_movie_added(data):
    """
    Auto-tag a newly-added Radarr movie with the default movie rule when:
      - the movie has no episeerr- tag already, and
      - a default_movie_rule is configured in config.json
    """
    try:
        from movie_processor import get_radarr_settings, get_or_create_radarr_tag, _rule_to_tag_label

        movie = data.get('movie', {})
        movie_id = movie.get('id')
        movie_title = movie.get('title', f'movie_{movie_id}')

        if not movie_id:
            return jsonify({'status': 'error', 'message': 'No movie ID in payload'}), 400

        radarr_url, api_key = get_radarr_settings()
        if not radarr_url or not api_key:
            current_app.logger.warning("Radarr not configured — cannot process MovieAdded webhook")
            return jsonify({'status': 'error', 'message': 'Radarr not configured'}), 500

        headers = {'X-Api-Key': api_key}

        # Fetch full movie object from Radarr (payload tags may be stale on add)
        movie_resp = http.get(f"{radarr_url}/api/v3/movie/{movie_id}", headers=headers, timeout=10)
        if not movie_resp.ok:
            current_app.logger.error(f"Failed to fetch movie {movie_id}: {movie_resp.status_code}")
            return jsonify({'status': 'error', 'message': 'Failed to fetch movie from Radarr'}), 500
        movie_data = movie_resp.json()
        current_tag_ids = movie_data.get('tags', [])

        # Log this addition to the dashboard's activity feed regardless of source
        # (Radarr direct add, Xadarr, Episeerr's own add flow, etc.) — this webhook
        # fires for any newly-added movie.
        try:
            from activity_storage import save_added_event
            save_added_event(
                title=movie_title,
                service='Radarr',
                media_type='movie'
            )
        except Exception as e:
            current_app.logger.error(f"Failed to log movie addition to activity feed: {e}")

        # Build tag label map
        tags_resp = http.get(f"{radarr_url}/api/v3/tag", headers=headers, timeout=10)
        tag_map = {t['id']: t['label'] for t in (tags_resp.json() if tags_resp.ok else [])}

        # Already has an episeerr rule tag — nothing to do
        existing_episeerr = [tag_map.get(tid, '') for tid in current_tag_ids
                             if tag_map.get(tid, '').startswith('episeerr-')]
        if existing_episeerr:
            current_app.logger.info(f"🎬 '{movie_title}' already tagged: {existing_episeerr}")
            return jsonify({'status': 'success', 'message': 'Movie already tagged'}), 200

        # Look up default movie rule
        from episeerr import load_config
        config = load_config()
        default_movie_rule = config.get('default_movie_rule')
        movie_rules = config.get('movie_rules', {})

        if not default_movie_rule or default_movie_rule not in movie_rules:
            current_app.logger.info(
                f"🎬 '{movie_title}' added with no episeerr tag — "
                f"no default movie rule configured, skipping"
            )
            return jsonify({'status': 'success', 'message': 'No default movie rule configured'}), 200

        # Get or create the rule tag and apply it
        tag_id = get_or_create_radarr_tag(default_movie_rule, radarr_url, api_key)
        if not tag_id:
            return jsonify({'status': 'error', 'message': 'Failed to get/create rule tag'}), 500

        if tag_id not in current_tag_ids:
            movie_data['tags'] = current_tag_ids + [tag_id]
            update_resp = http.put(
                f"{radarr_url}/api/v3/movie/{movie_id}",
                headers=headers,
                json=movie_data,
                timeout=10
            )
            if update_resp.ok:
                tag_label = _rule_to_tag_label(default_movie_rule)
                current_app.logger.info(
                    f"🎬 Auto-tagged '{movie_title}' → '{tag_label}' (rule: {default_movie_rule})"
                )
            else:
                current_app.logger.error(
                    f"Failed to tag '{movie_title}': {update_resp.status_code} {update_resp.text[:200]}"
                )
                return jsonify({'status': 'error', 'message': 'Failed to update movie tags'}), 500

        return jsonify({'status': 'success', 'message': f'Tagged with {default_movie_rule}'}), 200

    except Exception as e:
        current_app.logger.error(f"Error in MovieAdded handler: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': str(e)}), 500
