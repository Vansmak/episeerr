import os
import re
import sys
import requests
import logging
from log_handlers import SelfHealingRotatingFileHandler, SelfHealingFileHandler
import json
import shutil
import time
from dotenv import load_dotenv
from datetime import datetime, timezone
import threading
import subprocess
import pending_deletions
from episeerr import normalize_url
from episeerr_utils import reconcile_series_drift, http
from logging_config import main_logger as logger
# Load environment variables
load_dotenv()

# ============================================================
# DATABASE SUPPORT - Get settings from DB first, fallback to .env
# ============================================================
from settings_db import get_sonarr_config, get_service

def get_sonarr_settings():
    config = get_sonarr_config()
    if config:
        return normalize_url(config.get('url')), config.get('api_key')
    # Fallback to env
    return normalize_url(os.getenv('SONARR_URL')), os.getenv('SONARR_API_KEY')


def get_tautulli_settings():
    config = get_service('tautulli', 'default')
    if config:
        return normalize_url(config.get('url')), config.get('api_key')
    # Fallback to env
    return normalize_url(os.getenv('TAUTULLI_URL')), os.getenv('TAUTULLI_API_KEY')

# Track processed episodes to prevent duplicates
processed_jellyfin_episodes = set()

# Define log paths
LOG_PATH = os.getenv('LOG_PATH', '/app/logs/app.log')
MISSING_LOG_PATH = os.getenv('MISSING_LOG_PATH', '/app/logs/missing.log')
CLEANUP_LOG_PATH = os.getenv('CLEANUP_LOG_PATH', '/app/logs/cleanup.log')

# Ensure log directories exist
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
os.makedirs(os.path.dirname(MISSING_LOG_PATH), exist_ok=True)
os.makedirs(os.path.dirname(CLEANUP_LOG_PATH), exist_ok=True)


# Global variables for session tracking
active_polling_sessions = {}
polling_threads = {}
polling_lock = threading.Lock()
# Global variables for active polling system

processed_episodes = {}  # Track what we've already processed

# Configure root logger with minimal handlers (console only)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()  # Console logging only
    ]
)



# Create missing logger for missing series
missing_logger = logging.getLogger('missing')
missing_logger.setLevel(logging.INFO)
missing_logger.handlers.clear()  # Clear any inherited handlers
missing_logger.propagate = False  # Prevent propagation to root logger

# Add file handler for missing logger
missing_handler = SelfHealingFileHandler(MISSING_LOG_PATH)  # /app/logs/missing.log
missing_handler.setLevel(logging.INFO)
missing_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
missing_logger.addHandler(missing_handler)

# Add console handler for missing logger
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
missing_logger.addHandler(console_handler)



# Enhanced logging setup for cleanup operations
def setup_cleanup_logging():
    """Setup cleanup logging to write to BOTH console AND files."""
    # Create cleanup-specific logger
    cleanup_logger = logging.getLogger('cleanup')
    cleanup_logger.setLevel(logging.INFO)
    cleanup_logger.handlers.clear()  # Clear any inherited handlers
    cleanup_logger.propagate = False  # Prevent propagation to root logger
    
    # File handler for cleanup-specific log
    cleanup_file_handler = SelfHealingRotatingFileHandler(
        CLEANUP_LOG_PATH,  # /app/logs/cleanup.log
        maxBytes=5*1024*1024,  # 5 MB
        backupCount=5,
        encoding='utf-8'
    )
    cleanup_file_handler.setLevel(logging.INFO)
    cleanup_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    cleanup_file_handler.setFormatter(cleanup_formatter)
    
    # File handler for main app log (with CLEANUP prefix)
    main_file_handler = SelfHealingRotatingFileHandler(
        LOG_PATH,  # /app/logs/app.log
        maxBytes=10*1024*1024,  # 10 MB
        backupCount=3,
        encoding='utf-8'
    )
    main_file_handler.setLevel(logging.INFO)
    main_formatter = logging.Formatter('%(asctime)s - CLEANUP - %(levelname)s - %(message)s')
    main_file_handler.setFormatter(main_formatter)
    
    # Console handler for Docker logs
    console_handler_cleanup = logging.StreamHandler()
    console_handler_cleanup.setLevel(logging.INFO)
    console_formatter = logging.Formatter('%(asctime)s - CLEANUP - %(levelname)s - %(message)s')
    console_handler_cleanup.setFormatter(console_formatter)
    
    # Add handlers to cleanup logger
    cleanup_logger.addHandler(main_file_handler)
    cleanup_logger.addHandler(cleanup_file_handler)
    cleanup_logger.addHandler(console_handler_cleanup)
    
    return cleanup_logger

# Initialize cleanup logger
cleanup_logger = setup_cleanup_logging()

# Define global variables based on environment settings - DB FIRST!
SONARR_URL, SONARR_API_KEY = get_sonarr_settings()

# Initialize activity_storage with Sonarr config
try:
    from activity_storage import init_sonarr_config
    init_sonarr_config(SONARR_URL, SONARR_API_KEY)
    logger.info("✅ Activity storage initialized with Sonarr config")
except Exception as e:
    logger.warning(f"Could not initialize activity storage: {e}")

# Load settings from a JSON configuration file
def load_config():
    """Load configuration from JSON file."""
    config_path = os.getenv('CONFIG_PATH', '/app/config/config.json')
    
    # REMOVED: Backup on every load (was causing spam)
    with open(config_path, 'r') as file:
        config = json.load(file)
    
    # Ensure required keys are present with default values
    if 'rules' not in config:
        config['rules'] = {}
    
    return config


def save_config(config):
    """Load configuration from JSON file."""
    config_path = os.getenv('CONFIG_PATH', '/app/config/config.json')
    
    # REMOVED: Backup on every load (was causing spam)
    with open(config_path, 'r') as file:
        config = json.load(file)
    
    # Ensure required keys are present with default values
    if 'rules' not in config:
        config['rules'] = {}
    
    return config


def save_config(config):
    """Save configuration to JSON file with automatic backup."""
    config_path = os.getenv('CONFIG_PATH', '/app/config/config.json')
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    
    # Backup BEFORE saving (only when actually writing)
    if os.path.exists(config_path):
        backup_path = config_path + '.bak'
        try:
            shutil.copy2(config_path, backup_path)
            logger.debug(f"Backed up config.json to {backup_path}")
        except Exception as e:
            logger.warning(f"Could not backup config.json: {e}")
    
    # Save the config
    with open(config_path, 'w') as file:
        json.dump(config, file, indent=4)

def move_series_in_config(series_id, from_rule, to_rule):
    """
    Move a series from one rule to another in config.json, preserving activity data.
    This is called when tag drift is detected (user changed tag manually in Sonarr).
    
    Args:
        series_id: Sonarr series ID
        from_rule: Current rule name in config (from tag, may have different case)
        to_rule: Target rule name (from Sonarr tag, may have different case)
        
    Returns:
        bool: True if successful, False otherwise
    """
    try:
        config = load_config()
        
        # Case-insensitive lookup for from_rule
        actual_from_rule = None
        for rn in config['rules'].keys():
            if rn.lower() == from_rule.lower():
                actual_from_rule = rn
                break

        if not actual_from_rule:
            logger.error(f"Source rule '{from_rule}' not found in config")
            return False

        # Case-insensitive lookup for to_rule
        actual_to_rule = None
        for rn in config['rules'].keys():
            if rn.lower() == to_rule.lower():
                actual_to_rule = rn
                break
            
        if not actual_to_rule:
            logger.error(f"Target rule '{to_rule}' not found in config")
            return False
        
        # Get series data from source rule
        source_series = config['rules'][actual_from_rule].get('series', {})
        series_id_str = str(series_id)
        
        if series_id_str not in source_series:
            logger.warning(f"Series {series_id} not found in rule '{actual_from_rule}'")
            return False
        
        # Get the series data (preserve activity info)
        series_data = source_series[series_id_str]
        
        # Remove from source rule
        del source_series[series_id_str]
        logger.info(f"Removed series {series_id} from rule '{actual_from_rule}'")
        
        # Add to target rule
        target_series = config['rules'][actual_to_rule].setdefault('series', {})
        target_series[series_id_str] = series_data
        logger.info(f"Added series {series_id} to rule '{actual_to_rule}' (preserving activity data)")
        
        # Save config
        save_config(config)
        
        # Sync tag in Sonarr to ensure consistency (remove any duplicates)
        from episeerr_utils import sync_rule_tag_to_sonarr
        sync_rule_tag_to_sonarr(series_id, actual_to_rule)
        
        return True
        
    except Exception as e:
        logger.error(f"Error moving series {series_id}: {str(e)}")
        return False
    
def get_episode_details_by_id(episode_id):
    """Get episode details by episode ID from Sonarr."""
    try:
        url = f"{SONARR_URL}/api/v3/episode/{episode_id}"
        headers = {'X-Api-Key': SONARR_API_KEY}
        response = http.get(url, headers=headers, timeout=5)
        
        if response.ok:
            return response.json()
        else:
            logger.error(f"Failed to get episode {episode_id}: {response.status_code}")
            return None
            
    except Exception as e:
        logger.error(f"Error getting episode {episode_id}: {str(e)}")
        return None
    
def update_activity_date(series_id, season_number=None, episode_number=None, timestamp=None):
    """
    Update activity date in config.json (PRIMARY SOURCE).
    This becomes the authoritative date that overrides external services.
    """
    try:
        config = load_config()
        current_time = timestamp or int(time.time())
        
        # Find the series in rules and update activity_date
        updated = False
        for rule_name, rule_details in config['rules'].items():
            series_dict = rule_details.get('series', {})
            if str(series_id) in series_dict:
                # Get grace_scope to determine tracking method
                grace_scope = rule_details.get('grace_scope', 'series')
                
                if grace_scope == 'season':
                    # PER-SEASON TRACKING
                    # Ensure series data structure exists
                    if not isinstance(series_dict[str(series_id)], dict):
                        series_dict[str(series_id)] = {}
                    
                    series_data = series_dict[str(series_id)]
                    
                    # Update overall series activity (for Dormant timer)
                    series_data['activity_date'] = current_time
                    
                    # Ensure seasons dict exists
                    if 'seasons' not in series_data:
                        series_data['seasons'] = {}
                    
                    # Update specific season activity (for Grace timers)
                    season_key = str(season_number)
                    if season_key not in series_data['seasons']:
                        series_data['seasons'][season_key] = {}
                    
                    # Rewatching an earlier episode of this season shouldn't move
                    # tracked position backward (it previously made a season that
                    # was actually finished look mid-season again) — but a rewatch
                    # is still real engagement, so activity_date always refreshes.
                    existing_last_ep = series_data['seasons'][season_key].get('last_episode')
                    series_data['seasons'][season_key]['activity_date'] = current_time
                    if existing_last_ep is None or episode_number >= existing_last_ep:
                        series_data['seasons'][season_key]['last_episode'] = episode_number
                    else:
                        logger.info(
                            f"📺 Rewatch detected for series {series_id} S{season_number}: "
                            f"E{episode_number} behind tracked E{existing_last_ep} — "
                            f"activity refreshed, position kept"
                        )

                    logger.info(f"📺 Updated PER-SEASON activity for series {series_id} Season {season_number}: S{season_number}E{episode_number} at {datetime.fromtimestamp(current_time)}")
                else:
                    # PER-SERIES TRACKING (default/legacy behavior)
                    # Merge onto the existing entry rather than replacing it
                    # wholesale — a full replace here was silently wiping out
                    # activation_seasons/grace_cleaned/etc. on every watch event.
                    # Also keep last_season/last_episode forward-only: a rewatch
                    # of an earlier episode is still real engagement (activity_date
                    # always refreshes) but shouldn't regress tracked position —
                    # that previously made an already-finished season look
                    # mid-season again and defeated the premiere-catch reconcile.
                    existing = series_dict.get(str(series_id))
                    if not isinstance(existing, dict):
                        existing = {}
                    existing_season = existing.get('last_season')
                    existing_episode = existing.get('last_episode')
                    is_forward_or_new = (
                        existing_season is None
                        or (season_number, episode_number) >= (existing_season, existing_episode or 0)
                    )
                    updated_data = dict(existing)
                    updated_data['activity_date'] = current_time
                    if is_forward_or_new:
                        updated_data['last_season'] = season_number
                        updated_data['last_episode'] = episode_number
                    else:
                        logger.info(
                            f"📺 Rewatch detected for series {series_id}: "
                            f"S{season_number}E{episode_number} behind tracked "
                            f"S{existing_season}E{existing_episode} — activity refreshed, "
                            f"position kept"
                        )
                    series_dict[str(series_id)] = updated_data
                    logger.info(f"📺 Updated PER-SERIES activity for series {series_id}: S{season_number}E{episode_number} at {datetime.fromtimestamp(current_time)}")
                
                updated = True
                break
        
        if updated:
            save_config(config)
            logger.info(f"✅ Config saved - series {series_id} activity data updated")
            
            # NEW: Clear grace_cleaned flag - allows re-entry to grace cleanup
            try:
                config = load_config()  # Reload to ensure we have latest
                for rule_name, rule_details in config['rules'].items():
                    series_dict = rule_details.get('series', {})
                    if str(series_id) in series_dict:
                        series_data = series_dict[str(series_id)]
                        if isinstance(series_data, dict):
                            series_data['grace_cleaned'] = False
                            save_config(config)
                            logger.info(f"🔄 Watch detected - cleared grace_cleaned flag for series {series_id}")
                        break
            except Exception as e:
                logger.debug(f"Could not clear grace_cleaned flag: {e}")
            
            # NEW: Log watch event
            try:
                from activity_storage import save_watch_event
                
                # Get series title from Sonarr
                headers = {'X-Api-Key': SONARR_API_KEY}
                response = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers, timeout=5)
                
                if response.ok:
                    series_info = response.json()
                    save_watch_event(
                        series_id=series_id,
                        series_title=series_info['title'],
                        season=season_number,
                        episode=episode_number,
                        user="System"
                    )
            except Exception as e:
                logger.debug(f"Could not log watch event: {e}")
        else:
            logger.warning(f"Series {series_id} not found in any rule for activity update")
        
    except Exception as e:
        logger.error(f"Error updating activity date for series {series_id}: {str(e)}")

def get_activity_date_with_hierarchy(series_id, series_title=None, return_complete=False):
    """
    Get activity date using hierarchy: config.json, Tautulli, Jellyfin, Sonarr.
    
    Args:
        return_complete: If True, returns (timestamp, season, episode) when available
                        If False, returns just timestamp (existing behavior)
    """
    logger.info(f"🔍 Getting activity date for series {series_id} ({series_title})")
    
    # Step 1: Check config.json (PRIMARY SOURCE)
    config = load_config()
    for rule_name, rule_details in config['rules'].items():
        series_dict = rule_details.get('series', {})
        series_data = series_dict.get(str(series_id))
        if isinstance(series_data, dict):
            activity_date = series_data.get('activity_date')
            if activity_date:
                if return_complete:
                    last_season = series_data.get('last_season')
                    last_episode = series_data.get('last_episode')
                    if last_season and last_episode:
                        logger.info(f"✅ Using complete config data for series {series_id}: S{last_season}E{last_episode} at {datetime.fromtimestamp(activity_date)}")
                        return activity_date, last_season, last_episode
                    else:
                        logger.info(f"⚠️ Config has activity_date but missing season/episode data")
                        # Continue to external sources for complete data
                else:
                    logger.info(f"✅ Using config activity date for series {series_id}: {datetime.fromtimestamp(activity_date)}")
                    return activity_date
    
    logger.info(f"⚠️  No config activity date for series {series_id}")
    
    # Get Sonarr title if not provided
    if not series_title:
        try:
            headers = {'X-Api-Key': SONARR_API_KEY}
            response = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers, timeout=5)
            if response.ok:
                series_title = response.json().get('title')
                logger.info(f"Retrieved Sonarr title: {series_title}")
        except Exception as e:
            logger.warning(f"Failed to get Sonarr title for series {series_id}: {str(e)}")
    
    # Step 2: Check external services (only if title available)
    if series_title:
        # Check which external service is configured (user typically has one, not both)
        tautulli_url, tautulli_api_key = get_tautulli_settings()
        # jellyfin_url, jellyfin_api_key removed - integration handles this
        
        # Prefer Tautulli if both are configured (since it's more accurate for watch tracking)
        if tautulli_url and tautulli_api_key:
            logger.info(f"🔍 Checking Tautulli for '{series_title}'")
            
            # Use enhanced Tautulli function
            tautulli_result = get_tautulli_last_watched(series_title, return_complete=return_complete)
            if tautulli_result:
                if return_complete and isinstance(tautulli_result, tuple):
                    timestamp, season, episode = tautulli_result
                    logger.info(f"✅ Using complete Tautulli data for series {series_id}: S{season}E{episode} at {datetime.fromtimestamp(timestamp)}")
                    return timestamp, season, episode
                elif not return_complete:
                    logger.info(f"✅ Using Tautulli date for series {series_id}: {datetime.fromtimestamp(tautulli_result)}")
                    return tautulli_result
            logger.info(f"⚠️  No Tautulli date found for series {series_id}")
            
        # Jellyfin integration moved - not needed in core anymore
    # Step 3: Check Sonarr episode file dates (FINAL FALLBACK)
    logger.info(f"🔍 Checking Sonarr file dates for series {series_id}")
    sonarr_result = get_sonarr_latest_file_date(series_id)
    if sonarr_result:
        sonarr_date, sonarr_season, sonarr_episode, sonarr_episode_id = sonarr_result
        if return_complete:
            logger.info(f"✅ Using Sonarr file date for series {series_id}: S{sonarr_season}E{sonarr_episode} at {datetime.fromtimestamp(sonarr_date)}")
            return sonarr_date, sonarr_season, sonarr_episode
        else:
            logger.info(f"✅ Using Sonarr file date for series {series_id}: {datetime.fromtimestamp(sonarr_date)}")
            return sonarr_date
    
    logger.warning(f"⚠️  No activity date found for series {series_id}")
    if return_complete:
        return None, None, None
    return None

def get_episode_tracking_key(series_name, season, episode, user_name):
    """Generate unique key for tracking processed episodes"""
    return f"{series_name}:S{season}E{episode}:{user_name}"


def get_server_activity(filepath=None):
    """Read current viewing details from server webhook stored data."""
    try:
        if filepath is None:
            filepath = '/app/temp/data_from_server.json'
        if not os.path.exists(filepath):
            filepath = '/app/temp/data_from_tautulli.json'

        if not os.path.exists(filepath):
            # Normal for a scheduled/manual cleanup run (no argv webhook file) -
            # there's no webhook payload to read in that mode, not an error (#103).
            logger.debug(f"No webhook data file at {filepath} - not a webhook call")
            return None, None, None, None, None, False

        with open(filepath, 'r') as file:
            data = json.load(file)
        
        # Try server-prefix fields first (new format)
        series_title = data.get('server_title')
        season_number = data.get('server_season_num')
        episode_number = data.get('server_ep_num')
        thetvdb_id = data.get('thetvdb_id')
        themoviedb_id = data.get('themoviedb_id')
        
        # If not found, try plex-prefix fields (backward compatibility)
        if not all([series_title, season_number, episode_number]):
            series_title = data.get('plex_title')
            season_number = data.get('plex_season_num')
            episode_number = data.get('plex_ep_num')
        
        # Playback-start events set this: stage the next episode, but leave
        # every completion-triggered step to the later watched event.
        prefetch_only = bool(data.get('prefetch_only', False))

        if all([series_title, season_number, episode_number]):
            return (series_title, int(season_number), int(episode_number),
                    thetvdb_id, themoviedb_id, prefetch_only)

        logger.error(f"Required data fields not found in {filepath}")
        return None, None, None, None, None, False

    except Exception as e:
        logger.error(f"Failed to read or parse data from server webhook: {str(e)}")

    return None, None, None, None, None, False

def better_partial_match(webhook_title, sonarr_title):
    webhook_clean = webhook_title.lower().strip()
    sonarr_clean = sonarr_title.lower().strip()
    
    # Original bidirectional matching
    if webhook_clean in sonarr_clean or sonarr_clean in webhook_clean:
        return True
    
    # Check if they start with the same base title (for international variants)
    webhook_base = webhook_clean.split(':')[0].strip()
    sonarr_base = sonarr_clean.split(':')[0].strip()
    
    return webhook_base == sonarr_base and len(webhook_base) > 3

def get_series_id(series_name, thetvdb_id=None, themoviedb_id=None):
    """Fetch series ID by name from Sonarr with improved matching."""
    url = f"{SONARR_URL}/api/v3/series"
    headers = {'X-Api-Key': SONARR_API_KEY}
    try:
        response = http.get(url, headers=headers)
        if not response.ok:
            logger.error(f"Failed to fetch series from Sonarr: {response.status_code}")
            return None
        
        series_list = response.json()
        
        # 1. TVDB ID matching (most reliable)
        if thetvdb_id:
            try:
                tvdb_id_int = int(thetvdb_id)
                for series in series_list:
                    if series.get('tvdbId') == tvdb_id_int:
                        logger.info(f"Found TVDB ID match: {series['title']} (TVDB: {thetvdb_id})")
                        return series['id']
            except (ValueError, TypeError):
                pass
        
        # 2. TMDB ID matching
        if themoviedb_id:
            try:
                tmdb_id_int = int(themoviedb_id)
                for series in series_list:
                    if series.get('tmdbId') == tmdb_id_int:
                        logger.info(f"Found TMDB ID match: {series['title']} (TMDB: {themoviedb_id})")
                        return series['id']
            except (ValueError, TypeError):
                pass
        
        # 3. Exact title match
        for series in series_list:
            if series['title'].lower() == series_name.lower():
                logger.info(f"Found exact match: {series['title']}")
                return series['id']
        
        # 4. Match without year suffixes
        webhook_title_clean = re.sub(r'\s*\(\d{4}\)$', '', series_name).strip()
        for series in series_list:
            sonarr_title_clean = re.sub(r'\s*\(\d{4}\)$', '', series['title']).strip()
            if sonarr_title_clean.lower() == webhook_title_clean.lower():
                logger.info(f"Found match ignoring year: '{series['title']}' matches '{series_name}'")
                return series['id']
        
        
        
        # 5. Alternate title match (covers localized titles, e.g. Plex "Es - Welcome to Derry")
        def _norm(s):
            s = s.lower()
            s = re.sub(r'[^\w\s]', '', s)
            s = re.sub(r'\s+', ' ', s).strip()
            return s

        incoming_norm = _norm(series_name)
        for series in series_list:
            for alt in series.get('alternateTitles', []):
                alt_title = alt.get('title', '')
                if _norm(alt_title) == incoming_norm:
                    logger.info(f"Found alternate title match: '{alt_title}' in series '{series['title']}'")
                    return series['id']

        # 6. Log close matches for debugging
        close_matches = []
        for series in series_list:
            if series_name.lower() in series['title'].lower():
                close_matches.append(series['title'])

        if close_matches:
            missing_logger.info(f"Series not found in Sonarr: '{series_name}'. Possible matches: {close_matches}")
        else:
            missing_logger.info(f"Series not found in Sonarr: '{series_name}'. No close matches.")
        return None
        
    except Exception as e:
        logger.error(f"Error in series lookup: {str(e)}")
        return None

def get_episode_details(series_id, season_number):
    """Fetch details of episodes for a specific series and season from Sonarr."""
    url = f"{SONARR_URL}/api/v3/episode?seriesId={series_id}&seasonNumber={season_number}"
    headers = {'X-Api-Key': SONARR_API_KEY}
    response = http.get(url, headers=headers)
    if response.ok:
        return response.json()
    logger.error("Failed to fetch episode details.")
    return []

def monitor_or_search_episodes(episode_ids, action_option, series_id=None, series_title=None, get_type='episodes'):
    """Either monitor or trigger a search for episodes in Sonarr based on the action_option."""
    if not episode_ids:
        logger.info("No episodes to monitor/search")
        return
        
    monitor_episodes(episode_ids, True)
    if action_option == "search":
        trigger_episode_search_in_sonarr(episode_ids, series_id, series_title, get_type)


def monitor_episodes(episode_ids, monitor=True):
    """Set episodes to monitored or unmonitored in Sonarr."""
    if not episode_ids:
        return
        
    url = f"{SONARR_URL}/api/v3/episode/monitor"
    headers = {'X-Api-Key': SONARR_API_KEY, 'Content-Type': 'application/json'}
    data = {"episodeIds": episode_ids, "monitored": monitor}
    response = http.put(url, json=data, headers=headers)
    if response.ok:
        action = "monitored" if monitor else "unmonitored"
        logger.info(f"Episodes {episode_ids} successfully {action}.")
    else:
        logger.error(f"Failed to set episodes {action}. Response: {response.text}")


def fetch_episodes_by_ids(episode_ids):
    """Bulk-fetch Sonarr episodes by ID. Returns a list, or None on failure."""
    if not episode_ids:
        return []
    try:
        response = http.get(
            f"{SONARR_URL}/api/v3/episode",
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'episodeIds': list(episode_ids)},
            timeout=10,
        )
        if response.ok:
            return response.json()
        logger.error(f"Failed to bulk-fetch episodes: {response.status_code}")
    except Exception as e:
        logger.error(f"Error bulk-fetching episodes: {str(e)}")
    return None


def episodes_needing_search(episodes, episode_ids):
    """
    Return the requested episode IDs (in requested order) that have no file,
    i.e. the only ones a watch-triggered search should ask Sonarr for (#99).

    The watch path always searches individual episodes - including for
    'seasons' rules, where "get the season" means the episodes left in it.
    Season packs are only used when a series is first added (episeerr_utils).

    Returns [] when nothing is missing (no search should be sent).
    """
    on_disk = {ep.get('id') for ep in episodes if ep.get('hasFile')}
    return [i for i in episode_ids if i not in on_disk]


def trigger_episode_search_in_sonarr(episode_ids, series_id=None, series_title=None, get_type='episodes'):
    """
    Trigger a search for specified episodes in Sonarr and send pending notification
    
    Args:
        episode_ids: List of Sonarr episode IDs to search
        series_id: Sonarr series ID
        series_title: Series name for notifications
        get_type: Rule type - unused for the search itself; watch-triggered
                  searches are always per-episode (season packs are only for
                  newly added series, see episeerr_utils)
    """
    if not episode_ids:
        return
        
    url = f"{SONARR_URL}/api/v3/command"
    headers = {'X-Api-Key': SONARR_API_KEY, 'Content-Type': 'application/json'}

    # Never search an episode that is already on disk, and never send a
    # season-pack search from the watch path (issue #99). Without this, every
    # watch event on a full-season rule re-fired a SeasonSearch for the season
    # the user already has, and Sonarr could grab the pack again.
    # If the lookup fails, keep the old behaviour and search them all.
    episodes = fetch_episodes_by_ids(episode_ids)
    if episodes is not None:
        requested_count = len(episode_ids)
        episode_ids = episodes_needing_search(episodes, episode_ids)
        if not episode_ids:
            logger.info(
                f"Skipping search for {series_title or series_id}: all "
                f"{requested_count} requested episodes already have files"
            )
            return

    data = {"name": "EpisodeSearch", "episodeIds": episode_ids}
    response = http.post(url, json=data, headers=headers)

    episode = None

    if response.ok:
        logger.info(f"Episode search command sent to Sonarr for {len(episode_ids)} episode(s).")

        # Log search event
        if series_id and series_title and episode_ids:
            from activity_storage import save_search_event
            if episode is None:
                episode = get_episode_details_by_id(episode_ids[0])
            if episode:
                save_search_event(
                    series_id=series_id,
                    series_title=series_title,
                    season=episode['seasonNumber'],
                    episode=episode['episodeNumber'],
                    episode_ids=episode_ids
                )
    else:
        logger.error(f"Failed to send search command. Response: {response.text}")
        return
    
    # Send pending notification and store message ID
    if series_id and series_title:
        try:
            from notifications import send_notification
            
            episode_details = get_episode_details_by_id(episode_ids[0])
            if episode_details:
                season_number = episode_details['seasonNumber']
                episode_number = episode_details['episodeNumber']
                
                # Send notification using the notifications module
                send_notification(
                    "episode_search_pending",
                    series=series_title,
                    season=season_number,
                    episode=episode_number,
                    air_date=episode_details.get('airDateUtc'),
                    series_id=series_id
                )
        except Exception as e:
            logger.debug(f"Could not send pending notification: {str(e)}")
            import traceback
            logger.error(f"Traceback: {traceback.format_exc()}")

def unmonitor_episodes(episode_ids):
    """Unmonitor specified episodes in Sonarr."""
    if episode_ids:
        monitor_episodes(episode_ids, False)

def fetch_next_episodes_dropdown(series_id, season_number, episode_number, get_type, get_count,
                                  season_prefetch_lead=0):
    """
    Fetch next episodes using dropdown system (get_type + get_count).
    Assumes linear watching only.

    season_prefetch_lead (get_type='seasons' only, episeerr#105): instead of
    waiting until the current season is fully watched, start fetching the
    next season once only this many episodes remain in it. 0 (default)
    preserves the original wait-for-finale behavior.
    """
    # get_count=0 means don't fetch anything
    if get_count == 0 and get_type != 'all':
        logger.info("get_count=0: not fetching any next episodes")
        return []
    next_episode_ids = []

    try:
        if get_type == "all":
            # Get all episodes from current position forward
            all_episodes = fetch_all_episodes(series_id)
            sorted_episodes = sorted(all_episodes, key=lambda ep: (ep['seasonNumber'], ep['episodeNumber']))
            
            # Find current position and get everything after
            for ep in sorted_episodes:
                if (ep['seasonNumber'] > season_number or 
                    (ep['seasonNumber'] == season_number and ep['episodeNumber'] > episode_number)):
                    next_episode_ids.append(ep['id'])
            return next_episode_ids
            
        elif get_type == 'seasons':
            # Get X full seasons starting from remaining current season
            current_season_episodes = get_episode_details(series_id, season_number)
            remaining_current = [ep['id'] for ep in current_season_episodes if ep['episodeNumber'] > episode_number]
            next_episode_ids.extend(remaining_current)
            
            # Get additional full seasons if needed
            seasons_to_get = get_count if get_count is not None else 1
            lead = season_prefetch_lead or 0
            if not remaining_current or len(remaining_current) <= lead:
                # Current season finished (or within the configured prefetch
                # lead), get next X seasons
                for season_offset in range(1, seasons_to_get + 1):
                    season_episodes = get_episode_details(series_id, season_number + season_offset)
                    next_episode_ids.extend([ep['id'] for ep in season_episodes])
            elif seasons_to_get > 1:
                # Get additional seasons beyond current
                for season_offset in range(1, seasons_to_get):
                    season_episodes = get_episode_details(series_id, season_number + season_offset)
                    next_episode_ids.extend([ep['id'] for ep in season_episodes])
                    
            logger.info(f"Dropdown seasons mode: Found {len(next_episode_ids)} episodes across {seasons_to_get} seasons")
            return next_episode_ids
            
        else:  # episodes
            # Get specific number of episodes in linear order
            num_episodes = get_count if get_count is not None else 1
            
            # Get remaining episodes in current season first
            current_season_episodes = get_episode_details(series_id, season_number)
            remaining_episodes = [ep['id'] for ep in current_season_episodes if ep['episodeNumber'] > episode_number]
            next_episode_ids.extend(remaining_episodes)

            # If we need more episodes, get from subsequent seasons
            current_season_num = season_number + 1
            while len(next_episode_ids) < num_episodes:
                next_season_episodes = get_episode_details(series_id, current_season_num)
                if not next_season_episodes:
                    logger.info(f"No more episodes available after season {current_season_num - 1}")
                    break
                    
                remaining_needed = num_episodes - len(next_episode_ids)
                next_episode_ids.extend([ep['id'] for ep in next_season_episodes[:remaining_needed]])
                current_season_num += 1
                
                # Prevent infinite loops
                if current_season_num > season_number + 10:
                    logger.warning(f"Stopping after checking 10 seasons ahead")
                    break

            logger.info(f"Dropdown episodes mode: Found {len(next_episode_ids)} out of {num_episodes} requested")
            return next_episode_ids[:num_episodes]
            
    except Exception as e:
        logger.error(f"Error in dropdown fetch_next_episodes: {str(e)}")
        return []

def fetch_all_episodes(series_id):
    """Fetch all episodes for a series from Sonarr."""
    url = f"{SONARR_URL}/api/v3/episode?seriesId={series_id}"
    headers = {'X-Api-Key': SONARR_API_KEY}
    response = http.get(url, headers=headers)
    if response.ok:
        return response.json()
    logger.error("Failed to fetch all episodes.")
    return []

def get_tautulli_last_watched(series_title, return_complete=False):
    """
    Get last watched date from Tautulli - ENHANCED VERSION.
    
    Args:
        return_complete: If True, returns (timestamp, season, episode)
                        If False, returns just timestamp (existing behavior)
    """
    try:
        tautulli_url, tautulli_api_key = get_tautulli_settings()
        
        if not tautulli_url or not tautulli_api_key:
            logger.warning(f"Tautulli not configured")
            return None
        
        def normalize_title(title):
            title = title.lower()
            title = re.sub(r'\s*\(\d{4}\)', '', title)  # Remove year
            title = re.sub(r'[^\w\s]', ' ', title)      # Remove special chars
            return ' '.join(title.split())
        
        normalized_series_title = normalize_title(series_title)
        
        # Create smart title variations
        title_variations = [
            series_title,                                    # Original
            re.sub(r'\s*\(\d{4}\)', '', series_title),      # No year
            series_title.replace(": ", " - "),              # Colon variants
            series_title.replace(": ", " "),
            series_title.split(" (")[0],                     # Before parentheses
        ]
        
        # Try each variation (but limit API calls)
        for search_title in set(title_variations[:3]):  # Limit to top 3 variations
            normalized_search = normalize_title(search_title)
            logger.debug(f"Trying Tautulli title: '{search_title}'")
            
            params = {
                'apikey': tautulli_api_key,
                'cmd': 'get_history',
                'media_type': 'episode',
                'search': search_title,
                'length': 1
            }
            
            response = http.get(f"{tautulli_url}/api/v2", params=params, timeout=10)
            
            if not response.ok:
                logger.warning(f"Tautulli API error: {response.status_code}")
                continue
                
            data = response.json()
            
            if data.get('response', {}).get('result') != 'success':
                continue
            
            history = data.get('response', {}).get('data', {}).get('data', [])
            
            if not history:
                continue
                
            most_recent = history[0]
            entry_title = most_recent.get('grandparent_title', '')
            normalized_entry = normalize_title(entry_title)
            
            # Check if titles match
            if (normalized_entry == normalized_search or 
                normalized_entry in normalized_series_title or 
                normalized_series_title in normalized_entry):
                
                last_watched = most_recent.get('date')
                
                if last_watched:
                    try:
                        timestamp = int(last_watched)
                        
                        if return_complete:
                            # Extract season and episode data
                            season_num = most_recent.get('parent_media_index')  # Season number
                            episode_num = most_recent.get('media_index')        # Episode number
                            
                            if season_num and episode_num:
                                season = int(season_num)
                                episode = int(episode_num)
                                logger.info(f"Found complete Tautulli data for '{entry_title}': S{season}E{episode} at {datetime.fromtimestamp(timestamp)}")
                                return timestamp, season, episode
                            else:
                                # Fallback to timestamp with default season/episode
                                logger.info(f"Found Tautulli timestamp for '{entry_title}' with S1E1 fallback: {datetime.fromtimestamp(timestamp)}")
                                return timestamp, 1, 1
                        else:
                            # Existing behavior - just timestamp
                            logger.info(f"Found Tautulli watch for '{entry_title}': {datetime.fromtimestamp(timestamp)}")
                            return timestamp
                            
                    except (ValueError, TypeError):
                        continue
        
        logger.info(f"No Tautulli watch history found for '{series_title}'")
        return None
        
    except requests.exceptions.Timeout:
        logger.error(f"Tautulli timeout for series '{series_title}'")
        return None
    except Exception as e:
        logger.error(f"Tautulli error for series '{series_title}': {str(e)}")
        return None



def get_sonarr_latest_file_date(series_id):
    """Get the most recent episode file date from Sonarr, resolved to real episode info.

    Returns (timestamp, season, episode_number, episode_id) or None.
    """
    try:
        headers = {'X-Api-Key': SONARR_API_KEY}
        logger.info(f"Getting episode file dates for series {series_id}")

        response = http.get(f"{SONARR_URL}/api/v3/episodefile?seriesId={series_id}", headers=headers, timeout=10)

        if not response.ok:
            logger.error(f"Failed to get episode files for series {series_id}: {response.status_code}")
            return None

        episode_files = response.json()
        logger.debug(f"Sonarr found {len(episode_files)} episode files")

        if not episode_files:
            logger.warning(f"No episode files found for series {series_id}")
            return None

        latest_file_date = None
        latest_file = None

        for file_data in episode_files:
            date_added_str = file_data.get('dateAdded')
            if not date_added_str:
                logger.warning(f"Missing dateAdded for file {file_data.get('id')}")
                continue

            timestamp = parse_date_fixed(date_added_str, f"file {file_data.get('id')}")
            if timestamp and (not latest_file_date or timestamp > latest_file_date):
                latest_file_date = timestamp
                latest_file = file_data

        if not latest_file_date or not latest_file:
            logger.warning(f"No valid episode file dates found for series {series_id}")
            return None

        # Resolve episode info via episodeIds
        episode_ids = latest_file.get('episodeIds', [])
        if not episode_ids:
            logger.warning(f"Latest file {latest_file.get('id')} for series {series_id} has no episodeIds, cannot resolve episode info")
            return None

        try:
            ep_response = http.get(f"{SONARR_URL}/api/v3/episode/{episode_ids[0]}", headers=headers, timeout=10)
            if not ep_response.ok:
                logger.warning(f"Failed to look up episode {episode_ids[0]} for series {series_id}: {ep_response.status_code}")
                return None
            ep_data = ep_response.json()
            season = ep_data.get('seasonNumber')
            episode_number = ep_data.get('episodeNumber')
            episode_id = ep_data.get('id')
            logger.info(f"Latest file: S{season}E{episode_number} at {datetime.fromtimestamp(latest_file_date, tz=timezone.utc)} UTC")
            return latest_file_date, season, episode_number, episode_id
        except Exception as e:
            logger.warning(f"Failed to resolve episode info for latest file of series {series_id}: {e}")
            return None

    except requests.exceptions.Timeout:
        logger.error(f"Sonarr timeout for series {series_id}")
        return None
    except Exception as e:
        logger.error(f"Sonarr error for series {series_id}: {str(e)}")
        return None

def parse_date_fixed(date_str, context):
    """Parse date string with multiple formats - FIXED VERSION."""
    try:
        # Method 1: Handle Z suffix (UTC)
        if date_str.endswith('Z'):
            dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            timestamp = int(dt.timestamp())
            logger.debug(f"Parsed {context} ISO+Z: {timestamp} ({dt})")
            return timestamp
        
        # Method 2: Try direct ISO parsing
        try:
            dt = datetime.fromisoformat(date_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            timestamp = int(dt.timestamp())
            logger.debug(f"Parsed {context} ISO: {timestamp} ({dt})")
            return timestamp
        except ValueError:
            pass
        
        # Method 3: Strip milliseconds and try again
        if '.' in date_str:
            clean_date = re.sub(r'\.\d+', '', date_str)
            if clean_date.endswith('Z'):
                clean_date = clean_date.replace('Z', '+00:00')
            try:
                dt = datetime.fromisoformat(clean_date)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                timestamp = int(dt.timestamp())
                logger.debug(f"Parsed {context} no-ms: {timestamp} ({dt})")
                return timestamp
            except ValueError:
                pass
        
        logger.error(f"Could not parse date for {context}: '{date_str}'")
        return None
        
    except Exception as e:
        logger.error(f"Date parse error for {context}: {str(e)}")
        return None

def rule_to_legacy_params(rule):
    """Convert rule to legacy parameters for existing functions."""
    get_type = rule.get('get_type', 'episodes')
    get_count = rule.get('get_count', 1)
    keep_type = rule.get('keep_type', 'episodes') 
    keep_count = rule.get('keep_count', 1)
    
    # Convert get params
    if get_type == 'all':
        get_option = 'all'
    elif get_type == 'seasons':
        get_option = 'season' if get_count == 1 else str(get_count)
    else:
        get_option = str(get_count) if get_count is not None else '1'
    
    # Convert keep params
    if keep_type == 'all':
        keep_watched = 'all'
    elif keep_type == 'seasons':
        keep_watched = 'season' if keep_count == 1 else str(keep_count)
    else:
        keep_watched = str(keep_count) if keep_count else '1'
    
    return get_option, keep_watched

def parse_legacy_value(value):
    """Parse legacy string value to new format."""
    if value == 'all':
        return 'all', None
    elif value == 'season':
        return 'seasons', 1
    else:
        try:
            count = int(value)
            return 'episodes', count
        except (ValueError, TypeError):
            return 'episodes', 1

def find_episodes_leaving_keep_block(all_episodes, keep_type, keep_count, last_watched_season, last_watched_episode):
    """
    Find episodes that are leaving the keep block using dropdown system.
    These episodes should be deleted immediately (real-time cleanup).
    """
    episodes_leaving = []
    
    try:
        if keep_type == "all":
            # Keep everything, nothing leaves
            return []
            
        elif keep_type == "seasons":
            # Keep X seasons, episodes from older seasons leave. keep_count=0
            # must mean "keep nothing" (immediate delete after watching, per
            # the UI's own explanation text) rather than silently falling back
            # to 1 - `if keep_count else 1` treated 0 as falsy and kept the
            # current season regardless, same falsy-zero bug class get_count
            # elsewhere in this file already guards against.
            seasons_to_keep = keep_count if keep_count is not None else 1
            cutoff_season = last_watched_season - seasons_to_keep + 1

            episodes_leaving = [
                ep for ep in all_episodes
                if ep['seasonNumber'] < cutoff_season and ep.get('hasFile')
            ]

        else:  # episodes
            # Sort episodes by season/episode number
            sorted_episodes = sorted(all_episodes, key=lambda ep: (ep['seasonNumber'], ep['episodeNumber']))
            
            # Find the last watched episode index
            last_watched_index = None
            for i, ep in enumerate(sorted_episodes):
                if (ep['seasonNumber'] == last_watched_season and 
                    ep['episodeNumber'] == last_watched_episode):
                    last_watched_index = i
                    break
            
            if last_watched_index is not None:
                # Keep block: episodes_to_keep episodes ending with the one just watched
                keep_start_index = max(0, last_watched_index - keep_count + 1)
                
                # Episodes before the keep block are leaving
                episodes_with_files = [ep for ep in sorted_episodes if ep.get('hasFile')]
                
                for ep in episodes_with_files:
                    ep_index = next((i for i, se in enumerate(sorted_episodes) if se['id'] == ep['id']), None)
                    if ep_index is not None and ep_index < keep_start_index:
                        episodes_leaving.append(ep)
                
                logger.info(f"Keep block: episodes {keep_start_index} to {last_watched_index}, {len(episodes_leaving)} episodes leaving")
        
        return episodes_leaving
        
    except Exception as e:
        logger.error(f"Error finding episodes leaving keep block: {str(e)}")
        return []

def _next_season_first_episode(all_episodes, current_season):
    """Return the first regular episode of the next season after current_season
    (lowest season number > current_season, lowest episode number > 0), or None
    if Sonarr has no later season at all."""
    later = [
        ep for ep in all_episodes
        if ep.get('seasonNumber', 0) > current_season and ep.get('episodeNumber', 0) > 0
    ]
    if not later:
        return None
    next_season = min(ep['seasonNumber'] for ep in later)
    return min(
        (ep for ep in later if ep['seasonNumber'] == next_season),
        key=lambda e: e['episodeNumber']
    )


def _episode_in_sonarr_queue(series_id, episode_id):
    """True if episode_id is currently grabbed/downloading in Sonarr's queue.
    Returns None if the queue couldn't be read (caller decides how to treat it)."""
    try:
        resp = http.get(
            f"{SONARR_URL}/api/v3/queue/details",
            headers={'X-Api-Key': SONARR_API_KEY},
            params={'seriesId': series_id},
            timeout=10,
        )
        if not resp.ok:
            logger.warning(f"Sonarr queue check failed for series {series_id}: {resp.status_code}")
            return None
        data = resp.json()
        records = data.get('records', []) if isinstance(data, dict) else (data or [])
        return any(r.get('episodeId') == episode_id for r in records)
    except Exception as e:
        logger.warning(f"Sonarr queue check failed for series {series_id}: {e}")
        return None


def _next_episode_ready(all_episodes, current_season, series_id):
    """
    Finale gate for release_keep_on_finale (issue #97): should the keep window
    stay protected because the viewer can actually continue into the next season?

    Returns (ready, next_ep):
      - ready=True only if the next season's first regular episode already has a
        file, or is grabbed/downloading in Sonarr's queue right now.
      - A merely announced season (TBA / future air date / no file) is NOT ready,
        and neither is an aired-but-missing one: both release the finale.
      - A search fired during this same watch event (get-next or sequential
        advance) is async and doesn't count on its own — it only counts once
        Sonarr has actually grabbed something into the queue. In practice the
        playback-start prefetch (#62) has usually already queued it by the time
        the finale is marked watched.
      - If the queue can't be read, err on the side of keeping (not deleting).
    """
    next_ep = _next_season_first_episode(all_episodes, current_season)
    if not next_ep:
        return False, None
    if next_ep.get('hasFile'):
        return True, next_ep
    queued = _episode_in_sonarr_queue(series_id, next_ep.get('id'))
    if queued is None:
        return True, next_ep
    return queued, next_ep


def _find_episodes_in_keep_window(all_episodes, keep_type, keep_count, last_watched_season, last_watched_episode):
    """Return episodes currently protected by the keep block (have files, not slated for deletion)."""
    if keep_type == "all":
        return [ep for ep in all_episodes if ep.get('hasFile') and ep['seasonNumber'] > 0]

    leaving_ids = {
        ep['id'] for ep in find_episodes_leaving_keep_block(
            all_episodes, keep_type, keep_count, last_watched_season, last_watched_episode
        )
    }

    return [
        ep for ep in all_episodes
        if ep.get('hasFile')
        and ep['seasonNumber'] > 0
        and ep['id'] not in leaving_ids
        and (ep['seasonNumber'] < last_watched_season
             or (ep['seasonNumber'] == last_watched_season
                 and ep['episodeNumber'] <= last_watched_episode))
    ]


def get_real_watch_position(series_id, series_title=None):
    """
    Where a viewer actually is in a series, from real watch-tracked sources
    only (config.json, Tautulli) - deliberately stops short of
    get_activity_date_with_hierarchy()'s final fallback (latest Sonarr file
    date), since a download timestamp isn't a position in the show and would
    make sync_series_to_rule() never find anything to prune (the newest
    download always falls inside its own keep window).

    Returns (season, episode) or (None, None) if there's no real watch
    activity yet.
    """
    config = load_config()
    series_id_str = str(series_id)
    for rule_details in config['rules'].values():
        series_data = rule_details.get('series', {}).get(series_id_str)
        if isinstance(series_data, dict) and series_data.get('activity_date'):
            last_season = series_data.get('last_season')
            last_episode = series_data.get('last_episode')
            if last_season and last_episode:
                return last_season, last_episode

    if not series_title:
        try:
            headers = {'X-Api-Key': SONARR_API_KEY}
            response = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers, timeout=5)
            if response.ok:
                series_title = response.json().get('title')
        except Exception as e:
            logger.warning(f"get_real_watch_position: failed to get Sonarr title for series {series_id}: {str(e)}")

    if series_title:
        tautulli_url, tautulli_api_key = get_tautulli_settings()
        if tautulli_url and tautulli_api_key:
            tautulli_result = get_tautulli_last_watched(series_title, return_complete=True)
            if tautulli_result and isinstance(tautulli_result, tuple):
                _, season, episode = tautulli_result
                if season and episode:
                    return season, episode

    return None, None


def sync_series_to_rule(series_id, series_title, rule_name, rule_config, starting_season=1):
    """
    Opt-in: make an EXISTING series' monitoring actually match rule_config's
    keep/get window, instead of just changing which rule owns it going
    forward (the default behavior of plain rule assignment/reassignment).

    - Monitors (and optionally searches) whatever the get window is missing.
    - Anything already downloaded that falls outside the keep+get window is
      queued to Pending Deletions for review via _queue_or_delete_episodes'
      dry-run path - is_dry_run is hard-forced True here regardless of the
      global/rule dry_run setting, so this can only ever propose a deletion,
      never perform one.

    Skipped entirely for get_count==0 rules (get_type != 'all') - the
    existing "stop everything" special case in episeerr.py's
    _assign_series_ids_to_rule already handles that, with simpler,
    already-relied-upon unmonitor behavior.

    Returns {'monitored': int, 'searched': int, 'queued': int}.
    """
    result = {'monitored': 0, 'searched': 0, 'queued': 0}

    get_type = rule_config.get('get_type', 'episodes')
    get_count = rule_config.get('get_count', 1)
    keep_type = rule_config.get('keep_type', 'episodes')
    keep_count = rule_config.get('keep_count', 1)
    action_option = rule_config.get('action_option', 'monitor')

    if get_count == 0 and get_type != 'all':
        logger.info(
            f"sync_series_to_rule: get_count=0 for rule '{rule_name}' - skipping, "
            f"handled by the existing stop-everything path"
        )
        return result

    season, episode = get_real_watch_position(series_id, series_title)
    if season is None:
        season, episode = starting_season, 0
        logger.info(f"sync_series_to_rule: no real watch activity for series {series_id} - anchoring at S{season}E0")
    else:
        logger.info(f"sync_series_to_rule: anchoring series {series_id} at real position S{season}E{episode}")

    all_episodes = fetch_all_episodes(series_id)
    if not all_episodes:
        logger.warning(f"sync_series_to_rule: no episodes found for series {series_id}")
        return result

    headers = {'X-Api-Key': SONARR_API_KEY}

    # ADD: monitor (and optionally search) the get window
    add_ids = set(fetch_next_episodes_dropdown(series_id, season, episode, get_type, get_count))
    by_id = {ep['id']: ep for ep in all_episodes}
    to_monitor = [eid for eid in add_ids if by_id.get(eid) and not by_id[eid].get('monitored')]

    if to_monitor:
        resp = http.put(
            f"{SONARR_URL}/api/v3/episode/monitor",
            headers=headers,
            json={"episodeIds": to_monitor, "monitored": True}
        )
        if resp.ok:
            result['monitored'] = len(to_monitor)
            logger.info(f"sync_series_to_rule: monitored {len(to_monitor)} episodes for series {series_id}")
        else:
            logger.error(f"sync_series_to_rule: failed to monitor episodes for series {series_id}: {resp.text}")

    if action_option == 'search' and add_ids:
        already_covered = {ep['id'] for ep in all_episodes if ep.get('hasFile')}
        try:
            import episeerr_utils
            already_covered |= episeerr_utils.episodes_already_in_sonarr_queue(series_id, headers=headers)
        except Exception as e:
            logger.warning(f"sync_series_to_rule: queue check failed for series {series_id}: {e}")

        still_needed = [eid for eid in add_ids if eid not in already_covered]
        if still_needed:
            srch_resp = http.post(
                f"{SONARR_URL}/api/v3/command",
                headers=headers,
                json={"name": "EpisodeSearch", "episodeIds": still_needed}
            )
            if srch_resp.ok:
                result['searched'] = len(still_needed)
                logger.info(f"sync_series_to_rule: triggered search for {len(still_needed)} episodes, series {series_id}")
            else:
                logger.error(f"sync_series_to_rule: search failed for series {series_id}: {srch_resp.text}")

    # PRUNE: anything with a file outside keep-window ∪ add-window, unprotected
    keep_ids = {
        ep['id'] for ep in _find_episodes_in_keep_window(all_episodes, keep_type, keep_count, season, episode)
    }
    preserved_ids = keep_ids | add_ids

    prune_candidates = [
        ep for ep in all_episodes
        if ep.get('hasFile')
        and ep['id'] not in preserved_ids
        and not is_anchor_episode(ep, series_id=series_id, check_always_have=True)
    ]

    if prune_candidates:
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        queue_result = _queue_or_delete_episodes(
            prune_candidates, series_id, series_title, is_dry_run=True,
            reason="Rule sync", rule_name=rule_name, date_source="Manual rule sync",
            date_value=today, all_episodes=all_episodes
        )
        result['queued'] = len(queue_result.get('queued_ids', []))
        logger.info(f"sync_series_to_rule: queued {result['queued']} episodes for review, series {series_id}")

    return result


def process_episodes_for_webhook(series_id, season_number, episode_number, rule, series_title=None,
                                 prefetch_only=False):
    """
    Clean webhook processing - ONLY handles real-time episode management.
    Grace cleanup happens separately during scheduled cleanup (every 6 hours).

    Activation gate (+ modifier):
      If the watched series/season is in 'held' state and the watched episode is
      NOT the activation episode, get_count logic is suppressed (only activity
      date is updated).  If the watched episode IS the activation episode, the
      season is released to 'active' and normal processing runs.

    Sequential mode (eN+ without s prefix):
      After normal processing, if the watched episode is the season finale the
      next season's activation episode is grabbed and set to held.

    Prefetch-only mode (playback start):
      Starting an episode is not finishing it, so a playback-start event runs
      the get_count fetch (staging the next episode, issue #62) and nothing
      else.  Every step whose trigger is *completion* is suppressed: keep-window
      deletion, finale keep-release, sequential season advance, series-ended
      unmonitor, and unmonitoring the episode currently being played.  Those all
      run later on the real watched event.  This is what keeps the "episode you
      are mid-watch on gets deleted" bug fixed while still allowing the prefetch.
    """
    try:
        logger.info(f"Processing webhook for series {series_id}: S{season_number}E{episode_number}")

        # Parse rule using dropdown format
        if 'get_type' in rule and 'get_count' in rule:
            get_type = rule.get('get_type', 'episodes')
            get_count = rule.get('get_count', 1)
            keep_type = rule.get('keep_type', 'episodes')
            keep_count = rule.get('keep_count', 1)
        else:
            get_option, keep_watched = rule_to_legacy_params(rule)
            get_type, get_count = parse_legacy_value(get_option)
            keep_type, keep_count = parse_legacy_value(keep_watched)

        # ── Activation gate check ──────────────────────────────────────────
        always_have = rule.get('always_have', '')
        parsed_ah = parse_always_have(always_have) if always_have else None
        skip_rule_processing = False

        if parsed_ah and (parsed_ah['has_plus'] or parsed_ah['has_c']):
            config = load_config()
            rule_name = _find_rule_name_for_series(series_id, config)
            if rule_name:
                sid = str(series_id)
                series_data = config['rules'][rule_name]['series'].get(sid, {})
                act_seasons = series_data.get('activation_seasons', {})
                season_state = act_seasons.get(str(season_number))

                # 'premiere_held' is the 'c' token's equivalent of 'held' (#102) -
                # released the same way, by watching the activation episode.
                if season_state in ('held', 'premiere_held'):
                    activation_ep = parsed_ah['activation_ep']
                    if activation_ep and episode_number == activation_ep:
                        # Release this season — rule runs normally from here
                        act_seasons[str(season_number)] = 'active'
                        config['rules'][rule_name]['series'][sid]['activation_seasons'] = act_seasons
                        save_config(config)
                        logger.info(
                            f"Activation released: series {series_id} "
                            f"S{season_number}E{episode_number}"
                        )
                    else:
                        skip_rule_processing = True
                        logger.info(
                            f"Series {series_id} S{season_number} still held "
                            f"(activation ep is E{activation_ep}); skipping get_count"
                        )

        # ── Always update activity date ────────────────────────────────────
        update_activity_date(series_id, season_number, episode_number)

        # Get all episodes once (used for current-ep lookup, keep block, and
        # optional sequential finale check)
        all_episodes = fetch_all_episodes(series_id)
        current_episode = next(
            (ep for ep in all_episodes
             if ep['seasonNumber'] == season_number and ep['episodeNumber'] == episode_number),
            None
        )

        if not current_episode:
            logger.error(f"Could not find current episode S{season_number}E{episode_number}")
            return

        # Keep's anchor is whatever's reported watched - "Keep N" should mean N
        # episodes actually exist, not N positions that may or may not have
        # files (episeerr discussion #102). If the rule wants this episode to
        # stay present (monitor_watched, default True) but it has no file for
        # any reason (a race with an earlier cleanup, watched-status synced in
        # from somewhere that isn't a local play), actively fetch it instead
        # of silently leaving the keep window empty. Respects the rule's own
        # action_option the same way Get does - only actually searches if
        # the rule says to, otherwise just monitors and leaves it to Sonarr's
        # own RSS. Unmonitoring on completion (the "done with it" case below)
        # is unaffected - these are mutually exclusive on monitor_watched.
        if rule.get('monitor_watched', True):
            if not prefetch_only and not current_episode.get('hasFile', False):
                monitor_or_search_episodes(
                    [current_episode['id']], rule.get('action_option', 'monitor'),
                    series_id, series_title, get_type
                )
                logger.info(
                    f"Keep anchor S{season_number}E{episode_number} has no file — "
                    f"triggered {rule.get('action_option', 'monitor')} to get it"
                )
        elif not prefetch_only:
            unmonitor_episodes([current_episode['id']])

        if not skip_rule_processing:
            # GET NEXT EPISODES using dropdown system
            next_episode_ids = fetch_next_episodes_dropdown(
                series_id, season_number, episode_number, get_type, get_count,
                season_prefetch_lead=rule.get('season_prefetch_lead', 0)
            )

            if next_episode_ids:
                monitor_or_search_episodes(
                    next_episode_ids, rule.get('action_option', 'monitor'),
                    series_id, series_title, get_type
                )
                logger.info(f"Processed {len(next_episode_ids)} next episodes")

            if prefetch_only:
                logger.info(
                    f"Prefetch-only (playback start) for {series_title or series_id} "
                    f"S{season_number}E{episode_number} — skipping keep-window cleanup"
                )
                return

            # IMMEDIATE DELETION: Episodes leaving keep block (real-time cleanup)
            episodes_leaving_keep_block = find_episodes_leaving_keep_block(
                all_episodes, keep_type, keep_count, season_number, episode_number
            )

            if episodes_leaving_keep_block:
                episodes_to_delete = [
                    ep for ep in episodes_leaving_keep_block
                    if not is_anchor_episode(ep, series_id)
                ]

                if episodes_to_delete:
                    episodes_with_files = [
                        ep for ep in episodes_to_delete
                        if ep.get('episodeFileId')
                    ]
                    if episodes_with_files:
                        keep_rule_config = load_config()
                        keep_rule_name = _find_rule_name_for_series(series_id, keep_rule_config)
                        delete_episodes_immediately(
                            episodes_with_files,
                            series_id,
                            series_title or f"Series {series_id}",
                            reason=f"Keep Rule (keeping {keep_count} {keep_type})",
                            rule_dry_run=rule.get('dry_run', False),
                            rule_name=keep_rule_name,
                            all_episodes=all_episodes
                        )
                        logger.info(
                            f"Immediately deleted {len(episodes_with_files)} episodes leaving keep block"
                        )

                protected_anchors = [
                    ep for ep in episodes_leaving_keep_block
                    if is_anchor_episode(ep, series_id)
                ]
                for ep in protected_anchors:
                    logger.info(
                        f"🔒 Protected anchor S{ep.get('seasonNumber')}E{ep.get('episodeNumber')} "
                        f"from keep rule deletion"
                    )

        # ── Season finale: release keep protection unless the next episode is ready ─
        # Runs before the sequential advance below on purpose: that advance (and
        # the get-next above) only fires an async Sonarr search, so it can't make
        # the next episode "ready" within this event anyway. _next_episode_ready
        # only trusts a file on disk or a real grab in Sonarr's queue (#97).
        if rule.get('release_keep_on_finale', False) and not skip_rule_processing and not prefetch_only:
            season_eps = sorted(
                [ep for ep in all_episodes
                 if ep['seasonNumber'] == season_number and ep['seasonNumber'] > 0],
                key=lambda e: e['episodeNumber']
            )
            is_finale = bool(season_eps and episode_number == season_eps[-1]['episodeNumber'])

            if is_finale:
                next_ready, next_ep = _next_episode_ready(all_episodes, season_number, series_id)
                if next_ep:
                    next_label = f"S{next_ep['seasonNumber']:02d}E{next_ep['episodeNumber']:02d}"
                    why = f"next episode {next_label} not yet available"
                else:
                    next_label = None
                    why = "no next season"
                if next_ready:
                    state = 'downloaded' if next_ep.get('hasFile') else 'queued'
                    logger.info(
                        f"🏁 {series_title or series_id} S{season_number} finale: "
                        f"next episode {next_label} {state} — keep protection unchanged"
                    )
                else:
                    kept = _find_episodes_in_keep_window(
                        all_episodes, keep_type, keep_count, season_number, episode_number
                    )
                    releasable = [ep for ep in kept if not is_anchor_episode(ep, series_id)]
                    title = series_title or f"Series {series_id}"
                    ep_list = ', '.join(
                        f"S{ep['seasonNumber']:02d}E{ep['episodeNumber']:02d}"
                        for ep in releasable
                    )

                    if releasable:
                        grace_watched = rule.get('grace_watched')
                        if grace_watched:
                            logger.info(
                                f"🏁 {title} S{season_number} finale — {why}, releasing: "
                                f"{len(releasable)} kept episode(s) released from keep protection, "
                                f"entering grace period ({grace_watched}d): {ep_list}"
                            )
                        else:
                            releasable_with_files = [
                                ep for ep in releasable
                                if ep.get('episodeFileId')
                            ]
                            if releasable_with_files:
                                finale_config = load_config()
                                finale_rule_name = _find_rule_name_for_series(series_id, finale_config)
                                delete_episodes_immediately(
                                    releasable_with_files, series_id, title,
                                    reason=f"Season finale, {why} (released from keep)",
                                    rule_dry_run=rule.get('dry_run', False),
                                    rule_name=finale_rule_name,
                                    all_episodes=all_episodes
                                )
                                logger.info(
                                    f"🏁 {title} S{season_number} finale — {why}, releasing: "
                                    f"deleted {len(releasable_with_files)} episode(s) released from keep. "
                                    f"Episodes: {ep_list}"
                                )
                    else:
                        logger.info(
                            f"🏁 {title} S{season_number} finale — {why}: "
                            f"no releasable kept episodes (all anchor-protected)"
                        )

        # ── Sequential mode: advance to next season on finale ──────────────
        # A released 'c' token (#102) hands off into the same advance-on-finale
        # logic as e1+ sequential mode, continuing chronologically from whatever
        # season the viewer actually started at - not just from e1+'s season 1.
        if (parsed_ah and not skip_rule_processing and not prefetch_only
                and ((parsed_ah['has_plus'] and parsed_ah['is_sequential']) or parsed_ah['has_c'])):
            _advance_sequential_if_finale(
                series_id, season_number, episode_number, rule, series_title, all_episodes
            )

        # ── Series ended: unmonitor season + series (opt-in) ────────────────
        if rule.get('unmonitor_on_series_ended', False) and not skip_rule_processing and not prefetch_only:
            _unmonitor_if_series_ended(
                series_id, season_number, series_title
            )

        logger.info(f"✅ Webhook processing complete for {series_id}")

    except Exception as e:
        logger.error(f"Error in webhook processing: {str(e)}")


def _advance_sequential_if_finale(series_id, season_number, episode_number, rule,
                                   series_title, all_episodes):
    """
    For sequential (eN+) mode: if the watched episode is the season finale,
    grab the next season's activation episode and set it to held state.
    Does nothing if the series is ended or next season data is unavailable.
    """
    try:
        # Determine if this episode is the season finale
        season_eps = sorted(
            [ep for ep in all_episodes
             if ep['seasonNumber'] == season_number and ep['seasonNumber'] > 0],
            key=lambda e: e['episodeNumber']
        )
        if not season_eps or episode_number != season_eps[-1]['episodeNumber']:
            return  # Not the finale

        # Check if series is ended
        headers = {'X-Api-Key': SONARR_API_KEY}
        try:
            sr = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers)
            if sr.ok and sr.json().get('status', '').lower() == 'ended':
                logger.info(
                    f"Sequential advance skipped: series {series_id} is ended"
                )
                return
        except Exception:
            pass

        always_have = rule.get('always_have', '')
        parsed_ah = parse_always_have(always_have)
        activation_ep = parsed_ah['activation_ep']
        if activation_ep is None:
            return

        next_season = season_number + 1
        target_ep = next(
            (ep for ep in all_episodes
             if ep['seasonNumber'] == next_season and ep['episodeNumber'] == activation_ep),
            None
        )
        if not target_ep:
            logger.info(
                f"Sequential advance: no S{next_season}E{activation_ep} found for series {series_id}"
            )
            return

        # Monitor the next season's activation episode
        monitor_resp = http.put(
            f"{SONARR_URL}/api/v3/episode/monitor",
            headers=headers,
            json={"episodeIds": [target_ep['id']], "monitored": True}
        )
        if not monitor_resp.ok:
            logger.error(
                f"Sequential advance: failed to monitor S{next_season}E{activation_ep}: "
                f"{monitor_resp.text}"
            )
            return

        if rule.get('action_option', 'monitor') == 'search':
            http.post(
                f"{SONARR_URL}/api/v3/command",
                headers=headers,
                json={"name": "EpisodeSearch", "episodeIds": [target_ep['id']]}
            )

        logger.info(
            f"Sequential advance: grabbed S{next_season}E{activation_ep} "
            f"for series {series_id} ({series_title})"
        )

        # Set next season to held state
        config = load_config()
        rule_name = _find_rule_name_for_series(series_id, config)
        if rule_name:
            sid = str(series_id)
            series_data = config['rules'][rule_name]['series'].setdefault(sid, {})
            series_data.setdefault('activation_seasons', {})[str(next_season)] = 'held'
            save_config(config)
            logger.info(
                f"Sequential advance: set S{next_season} to held for series {series_id}"
            )

    except Exception as e:
        logger.error(f"_advance_sequential_if_finale error: {e}", exc_info=True)


def _unmonitor_if_series_ended(series_id, season_number, series_title):
    """
    If Sonarr reports this series as ended (status=='ended'), unmonitor the
    season just watched and the series itself. Idempotent (skips PUT calls
    when already unmonitored) and scoped only to the watched season — never
    touches other seasons.
    """
    try:
        headers = {'X-Api-Key': SONARR_API_KEY}
        sr = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers, timeout=5)
        if not sr.ok:
            logger.error(
                f"Series-ended check: failed to fetch series {series_id}: {sr.status_code}"
            )
            return

        series = sr.json()
        if str(series.get('status', '')).lower() != 'ended':
            return

        title = series_title or series.get('title') or f"Series {series_id}"
        seasons = series.get('seasons', [])
        season = next((s for s in seasons if s.get('seasonNumber') == season_number), None)

        changed = False

        if season and season.get('monitored', False):
            season['monitored'] = False
            changed = True
        elif not season:
            logger.warning(
                f"Series ended: season {season_number} not found on series {series_id}, "
                f"skipping season unmonitor"
            )

        series_needs_unmonitor = series.get('monitored', True)

        if changed or series_needs_unmonitor:
            series['monitored'] = False
            put_resp = http.put(
                f"{SONARR_URL}/api/v3/series/{series_id}",
                headers=headers,
                json=series
            )
            if not put_resp.ok:
                logger.error(
                    f"Series ended: failed to unmonitor series {series_id}/season "
                    f"{season_number}: {put_resp.status_code} {put_resp.text}"
                )
                return
            logger.info(
                f"🔒 Series ended: unmonitored S{season_number} and series for "
                f"'{title}' (id {series_id})"
            )
        else:
            logger.info(
                f"Series ended: '{title}' (id {series_id}) S{season_number} and series "
                f"already unmonitored, no-op"
            )

    except Exception as e:
        logger.error(f"_unmonitor_if_series_ended error: {e}", exc_info=True)


# ============================================================================
# GLOBAL SETTINGS & STORAGE GATE
# ============================================================================

def load_global_settings():
    """Load global settings including storage gate."""
    try:
        settings_path = os.path.join(os.getcwd(), 'config', 'global_settings.json')
        
        if os.path.exists(settings_path):
            with open(settings_path, 'r') as f:
                settings = json.load(f)
            
            # ADD THIS MIGRATION BLOCK:
            # MIGRATION: Add dry_run_mode if missing (default to True for safety)
            if 'dry_run_mode' not in settings:
                settings['dry_run_mode'] = True
                save_global_settings(settings)
                logger.info("✓ Migrated global_settings.json - added dry_run_mode: true")

            # MIGRATION: hold automation + missed watch-event reconciliation (default: off)
            if 'automation_held' not in settings:
                settings.setdefault('automation_held', False)
                settings.setdefault('reconcile_enabled', False)
                save_global_settings(settings)
                logger.info("✓ Migrated global_settings.json - added automation_held/reconcile settings")

            return settings
        else:
            # Default settings (already has dry_run_mode: True - good!)
            default_settings = {
                'global_storage_min_gb': None,
                'cleanup_interval_hours': 6,
                'dry_run_mode': True,
                'auto_assign_new_series': False,

                'notifications_enabled': False,
                'discord_webhook_url': '',
                'episeerr_url': 'http://localhost:5002',

                'automation_held': False,
                'reconcile_enabled': False
            }
            save_global_settings(default_settings)
            return default_settings
    except Exception as e:
        logger.error(f"Error loading global settings: {str(e)}")
        return {
            'global_storage_min_gb': None,
            'cleanup_interval_hours': 6,
            'dry_run_mode': True,
            'auto_assign_new_series': False,
            'notifications_enabled': False,
            'discord_webhook_url': '',
            'episeerr_url': 'http://localhost:5002',
            'automation_held': False,
            'reconcile_enabled': False
        }

def save_global_settings(settings):
    """Save global settings to file with automatic backup."""
    try:
        settings_path = os.path.join(os.getcwd(), 'config', 'global_settings.json')
        os.makedirs(os.path.dirname(settings_path), exist_ok=True)
        
        # Backup BEFORE saving (only when actually writing)
        if os.path.exists(settings_path):
            backup_path = settings_path + '.bak'
            try:
                shutil.copy2(settings_path, backup_path)
                logger.debug(f"Backed up global_settings.json to {backup_path}")
            except Exception as e:
                logger.warning(f"Could not backup global_settings.json: {e}")
        
        # Save the settings
        with open(settings_path, 'w') as f:
            json.dump(settings, f, indent=4)
        logger.info("Global settings saved successfully")
    except Exception as e:
        logger.error(f"Error saving global settings: {str(e)}")

def check_global_storage_gate():
    """Check if global storage gate allows cleanup to proceed."""
    try:
        global_settings = load_global_settings()
        storage_min_gb = global_settings.get('global_storage_min_gb')
        
        if not storage_min_gb:
            # No storage gate configured - always allow cleanup
            return True, None, "No global storage gate - cleanup always enabled"
        
        disk_info = get_sonarr_disk_space()
        if not disk_info:
            return False, storage_min_gb, "Could not get disk space information"
        
        current_free_gb = disk_info['free_space_gb']
        
        if current_free_gb < storage_min_gb:
            return True, storage_min_gb, f"Storage gate OPEN: {current_free_gb:.1f}GB < {storage_min_gb}GB threshold"
        else:
            return False, storage_min_gb, f"Storage gate CLOSED: {current_free_gb:.1f}GB >= {storage_min_gb}GB threshold"
        
    except Exception as e:
        logger.error(f"Error checking global storage gate: {str(e)}")
        return False, None, f"Storage gate error: {str(e)}"
    
def check_time_based_cleanup(series_id, rule):
    """
    Debug function for episeerr.py test routes.
    Production cleanup uses the 3 separate functions instead.
    """
    try:
        grace_watched = rule.get('grace_watched')
        grace_unwatched = rule.get('grace_unwatched')
        dormant_days = rule.get('dormant_days')
        
        if not any([grace_watched, grace_unwatched, dormant_days]):
            return False, "No time-based cleanup configured"
        
        # Get activity date for basic check
        activity_date = get_activity_date_with_hierarchy(series_id)
        
        if not activity_date:
            return False, "No activity date available"
        
        current_time = int(time.time())
        days_since_activity = (current_time - activity_date) / (24 * 60 * 60)
        
        # Simple check - just report what would happen
        if dormant_days and days_since_activity > dormant_days:
            return True, f"DORMANT: {days_since_activity:.1f}d > {dormant_days}d"
        elif grace_watched and days_since_activity > grace_watched:
            return True, f"GRACE WATCHED: {days_since_activity:.1f}d > {grace_watched}d"
        else:
            return False, f"PROTECTED: {days_since_activity:.1f}d since activity"
            
    except Exception as e:
        return False, f"Error: {str(e)}"

def _strip_modifiers(expr_part):
    """
    Strip trailing +/- modifiers from a single always_have expression part.
    Returns (base, has_plus, has_minus).

    The range dash in 's1e1-5' is between digits; modifier chars always follow
    the last alphanumeric/wildcard character, so regex .*[\\w*] captures the base.

    Examples:
      's*e1+'   → ('s*e1', True, False)
      's*e1+-'  → ('s*e1', True, True)
      's1e1-5'  → ('s1e1-5', False, False)
      'e1+'     → ('e1', True, False)
    """
    m = re.match(r'^(.*[\w*])([+\-]*)$', expr_part.strip())
    if not m:
        return expr_part.strip(), False, False
    base = m.group(1)
    mods = m.group(2)
    return base, ('+' in mods), ('-' in mods)


def parse_always_have(expression):
    """
    Parse an always_have expression string and return its components.

    Returns:
        base (str)          : expression with modifiers stripped
        has_plus (bool)     : activation (+) modifier present
        has_minus (bool)    : removable (-) modifier present
        has_c (bool)        : any part uses the 'c' (current season) token -
                               see resolve_current_season()/resolve_c_tokens().
                               Always tracks activation state and is never
                               cleanup-protected, regardless of +/- (#102) -
                               neither existing modifier combination gives
                               "track it, but don't protect it while waiting".
        is_sequential (bool): True when base starts with 'eN' (no season prefix)
        activation_ep (int) : episode number for activation / sequential advance
    """
    empty = {'base': '', 'has_plus': False, 'has_minus': False, 'has_c': False,
             'is_sequential': False, 'activation_ep': None}
    if not expression or not expression.strip():
        return empty

    expr = expression.strip().lower()
    # Normalize pilot alias before any other processing
    expr = re.sub(r'\bpilot\b', 'e1', expr)

    has_plus = False
    has_minus = False
    has_c = False
    base_parts = []

    for part in expr.split(','):
        part = part.strip()
        if not part:
            continue
        base_part, p_plus, p_minus = _strip_modifiers(part)
        has_plus = has_plus or p_plus
        has_minus = has_minus or p_minus
        if re.match(r'^sc(e\d+(?:-\d+)?)?$', base_part):
            has_c = True
        base_parts.append(base_part)

    if not base_parts:
        return empty

    base = ','.join(base_parts)
    # Sequential mode: first token starts with 'e' (no season prefix)
    is_sequential = base_parts[0].startswith('e')

    # Extract activation episode number from the first token
    activation_ep = None
    ep_m = re.search(r'e(\d+)$', base_parts[0])
    if ep_m:
        activation_ep = int(ep_m.group(1))

    return {
        'base': base,
        'has_plus': has_plus,
        'has_minus': has_minus,
        'has_c': has_c,
        'is_sequential': is_sequential,
        'activation_ep': activation_ep,
    }


_ALWAYS_HAVE_PART_RE = re.compile(
    r'^(?:all|s\*e\d+|sce\d+(?:-\d+)?|sc|s\d+e\d+(?:-\d+)?|s\d+(?:-\d+)?|e\d+)[+\-]*$',
    re.IGNORECASE,
)

_C_TOKEN_RE = re.compile(r'^sc(e\d+(?:-\d+)?)?$', re.IGNORECASE)


def resolve_current_season(all_episodes):
    """
    The highest season number with at least one episode whose air date has
    already passed - i.e. "whatever season the show is presently on" (#102's
    'c' token). An announced-but-unaired season doesn't count (nothing to
    download yet), nor does season 0 (specials). Returns None if no season
    has aired anything yet (e.g. a just-added, fully-upcoming series).
    """
    now = datetime.now(timezone.utc)
    aired_seasons = set()
    for ep in all_episodes:
        season = ep.get('seasonNumber', 0)
        if season <= 0:
            continue
        air_str = ep.get('airDateUtc', '')
        if not air_str:
            continue
        try:
            air_dt = datetime.fromisoformat(air_str.replace('Z', '+00:00'))
        except Exception:
            continue
        if air_dt < now:
            aired_seasons.add(season)
    return max(aired_seasons) if aired_seasons else None


def resolve_c_tokens(expression, current_season):
    """
    Substitute the 'c' (current season) token with its resolved literal
    season number for this evaluation pass - e.g. 'sce1-' -> 's5e1-' when
    resolve_current_season() says season 5 is current. Every other token is
    left untouched, so the result can be fed straight into
    parse_always_have()/is_protected_by_expression() unchanged.

    current_season=None (nothing has aired yet) drops any 'c' part entirely,
    since there's nothing to resolve it to yet.
    """
    if not expression or 'c' not in expression.lower():
        return expression

    resolved_parts = []
    for part in expression.split(','):
        raw = part.strip()
        base_part, has_plus, has_minus = _strip_modifiers(raw.lower())
        m = _C_TOKEN_RE.match(base_part)
        if not m:
            resolved_parts.append(raw)
            continue
        if current_season is None:
            continue
        ep_suffix = m.group(1) or ''
        mods = ('+' if has_plus else '') + ('-' if has_minus else '')
        resolved_parts.append(f's{current_season}{ep_suffix}{mods}')

    return ','.join(resolved_parts)


def validate_always_have_expression(expression):
    """
    Validate always_have expression syntax.
    Returns (is_valid: bool, error_msg: str | None).
    """
    if not expression or not expression.strip():
        return True, None

    expr = expression.strip().lower()
    expr = re.sub(r'\bpilot\b', 'e1', expr)

    for part in expr.split(','):
        part = part.strip()
        if not part:
            continue
        if not _ALWAYS_HAVE_PART_RE.match(part):
            return False, f"Invalid always_have expression part: '{part}'"

    return True, None


def _find_rule_name_for_series(series_id, config):
    """Return the rule name that owns this series_id, or None."""
    sid = str(series_id)
    for rule_name, rule_data in config.get('rules', {}).items():
        if sid in rule_data.get('series', {}):
            return rule_name
    return None


def is_held_activation_episode(series_name, season_number, episode_number):
    """
    Return (True, series_id) if this episode is the activation ep for a held+plus
    series/season, (False, None) otherwise.
    Called by integrations on playback start to fire rule execution immediately
    without waiting for the watch-completion threshold.
    """
    from episeerr import load_config
    series_id = get_series_id(series_name)
    if not series_id:
        return False, None
    config = load_config()
    rule_name = _find_rule_name_for_series(series_id, config)
    if not rule_name:
        return False, None
    rule = config['rules'][rule_name]
    always_have = rule.get('always_have', '')
    if not always_have:
        return False, None
    parsed_ah = parse_always_have(always_have)
    if not parsed_ah or not parsed_ah['has_plus']:
        return False, None
    sid = str(series_id)
    series_data = rule.get('series', {}).get(sid, {})
    act_seasons = series_data.get('activation_seasons', {})
    if act_seasons.get(str(season_number)) != 'held':
        return False, None
    activation_ep = parsed_ah['activation_ep']
    if activation_ep is None or int(episode_number) != int(activation_ep):
        return False, None
    return True, series_id


def is_protected_by_expression(season_num, episode_num, expression, total_seasons=None):
    """
    Check if a season/episode matches an always_have expression.

    Syntax (comma-separated for multiple):
      all        - every episode
      s1         - all episodes of season 1
      s1e1       - season 1 episode 1 only
      s1e1-5     - season 1 episodes 1 through 5
      s1-3       - all episodes of seasons 1 through 3
      s*e1       - episode 1 of every season (wildcard expands with total_seasons)

    Modifiers (+/-) are stripped before matching — this function only checks
    structural match, not activation state.
    """
    if not expression:
        return False

    expression = expression.strip().lower()
    # Normalize pilot alias
    expression = re.sub(r'\bpilot\b', 'e1', expression)
    if not expression:
        return False

    for part in expression.split(','):
        part = part.strip()
        if not part:
            continue

        # Strip trailing modifiers before structural matching
        part, _, _ = _strip_modifiers(part)
        if not part:
            continue

        if part == 'all':
            return True

        # eN without season prefix: matches episode N in any season (sequential base)
        if re.match(r'^e\d+$', part):
            try:
                if episode_num == int(part[1:]):
                    return True
            except ValueError:
                pass
            continue

        if not part.startswith('s'):
            continue

        # Wildcard season: s*eN
        if part.startswith('s*'):
            remainder = part[2:]
            if remainder.startswith('e'):
                try:
                    if episode_num == int(remainder[1:]):
                        return True
                except ValueError:
                    pass
            continue

        rest = part[1:]  # strip leading 's'

        if 'e' in rest:
            # s<season>e<ep> or s<season>e<ep_start>-<ep_end>
            e_idx = rest.index('e')
            try:
                target_season = int(rest[:e_idx])
            except ValueError:
                continue
            if season_num != target_season:
                continue
            ep_part = rest[e_idx + 1:]
            if '-' in ep_part:
                bounds = ep_part.split('-', 1)
                try:
                    if int(bounds[0]) <= episode_num <= int(bounds[1]):
                        return True
                except ValueError:
                    pass
            else:
                try:
                    if episode_num == int(ep_part):
                        return True
                except ValueError:
                    pass
        elif '-' in rest:
            # s<start>-<end>: season range, all episodes
            bounds = rest.split('-', 1)
            try:
                if int(bounds[0]) <= season_num <= int(bounds[1]):
                    return True
            except ValueError:
                pass
        else:
            # s<N>: entire season
            try:
                if season_num == int(rest):
                    return True
            except ValueError:
                pass

    return False


def process_always_have(series_id, expression, starting_season=None):
    """
    Monitor any episodes matching the always_have expression and trigger a search.
    Only ever adds monitoring — never unmonitors or deletes anything.

    Handles +/- modifier suffixes:
      +  activation modifier — sets per-season held state; skips if series already watched
      -  removable modifier  — no special grab logic, only affects anchor protection
    'c' (current season) token (#102): always tracked and never cleanup-protected,
    regardless of +/- — resolved fresh against live Sonarr data every call via
    resolve_current_season()/resolve_c_tokens().
    Sequential mode (eN without s prefix): grabs only the requested starting season's EN,
    falling back to the lowest-numbered season if starting_season is not in the series.
    """
    if not expression or not expression.strip():
        return

    # has_c is read from the ORIGINAL expression - resolve_c_tokens() below
    # rewrites 'c' into a literal season number for matching purposes, which
    # would otherwise make it indistinguishable from a plain sNe1 token.
    has_c = parse_always_have(expression)['has_c']

    headers = {'X-Api-Key': SONARR_API_KEY}

    try:
        resp = http.get(
            f"{SONARR_URL}/api/v3/episode?seriesId={series_id}",
            headers=headers
        )
        if not resp.ok:
            logger.error(f"process_always_have: failed to get episodes for series {series_id}: {resp.text}")
            return

        all_episodes = resp.json()

        resolved_expression = expression
        if has_c:
            current_season = resolve_current_season(all_episodes)
            resolved_expression = resolve_c_tokens(expression, current_season)
            if not resolved_expression:
                logger.info(
                    f"process_always_have: 'c' token but no season has aired yet for "
                    f"series {series_id} - nothing to grab"
                )
                return

        parsed = parse_always_have(resolved_expression)
        base = parsed['base']
        has_plus = parsed['has_plus']
        is_sequential = parsed['is_sequential']
        activation_ep = parsed['activation_ep']

        if not base:
            return

        # Collect unmonitored episodes that match the expression
        to_monitor = []
        grabbed_seasons = set()

        if is_sequential and activation_ep is not None:
            # Sequential mode: grab the requested season's activation ep (fallback to lowest)
            season_nums = sorted(set(
                ep['seasonNumber'] for ep in all_episodes
                if ep['seasonNumber'] > 0
            ))
            if season_nums:
                target_season = starting_season if starting_season and starting_season in season_nums else season_nums[0]
                for ep in all_episodes:
                    if ep['seasonNumber'] == target_season and ep['episodeNumber'] == activation_ep:
                        grabbed_seasons.add(target_season)
                        if not ep.get('monitored', False):
                            to_monitor.append(ep['id'])
                        break
        else:
            # Standard mode: grab all episodes matching the base expression
            for ep in all_episodes:
                season = ep.get('seasonNumber', 0)
                ep_num = ep.get('episodeNumber', 0)
                if season == 0:
                    continue
                if is_protected_by_expression(season, ep_num, base):
                    grabbed_seasons.add(season)
                    if not ep.get('monitored', False):
                        to_monitor.append(ep['id'])

        if not to_monitor:
            logger.info(
                f"process_always_have: no unmonitored matches for series {series_id} "
                f"with expression '{expression}'"
            )
        else:
            # Monitor matching episodes
            monitor_resp = http.put(
                f"{SONARR_URL}/api/v3/episode/monitor",
                headers=headers,
                json={"episodeIds": to_monitor, "monitored": True}
            )
            if not monitor_resp.ok:
                logger.error(
                    f"process_always_have: failed to monitor episodes for series {series_id}: "
                    f"{monitor_resp.text}"
                )
                return

            logger.info(
                f"process_always_have: monitored {len(to_monitor)} episodes for series {series_id} "
                f"(always_have: '{expression}')"
            )

            # Trigger search for the newly monitored episodes
            search_resp = http.post(
                f"{SONARR_URL}/api/v3/command",
                headers=headers,
                json={"name": "EpisodeSearch", "episodeIds": to_monitor}
            )
            if search_resp.ok:
                logger.info(f"process_always_have: triggered search for {len(to_monitor)} episodes")
            else:
                logger.error(f"process_always_have: search trigger failed: {search_resp.text}")

        # Initialize per-season held state for + modifier, or 'premiere_held' for
        # a 'c' token (#102) - a distinct state so is_anchor_episode never protects
        # it (unlike plain 'held'), while still letting the watched-event handler
        # recognize it as the thing being waited on and release/hand off from it.
        if (has_plus or has_c) and grabbed_seasons:
            config = load_config()
            rule_name = _find_rule_name_for_series(series_id, config)
            if rule_name:
                sid = str(series_id)
                series_data = config['rules'][rule_name]['series'].setdefault(sid, {})
                # Don't apply held state if the series already has watch history
                already_watched = series_data.get('activity_date') is not None
                if already_watched:
                    logger.info(
                        f"process_always_have: series {series_id} already has watch history — "
                        f"treating as active (no held state)"
                    )
                else:
                    act_seasons = series_data.setdefault('activation_seasons', {})
                    state = 'premiere_held' if has_c else 'held'
                    newly_held = []
                    for s in grabbed_seasons:
                        if str(s) not in act_seasons:
                            act_seasons[str(s)] = state
                            newly_held.append(s)
                    if newly_held:
                        save_config(config)
                        logger.info(
                            f"process_always_have: set {state} state for series {series_id} "
                            f"seasons {sorted(newly_held)}"
                        )

    except Exception as e:
        logger.error(f"process_always_have: error for series {series_id}: {e}", exc_info=True)


def is_anchor_episode(episode, series_id=None, check_always_have=True):
    """
    Check if an episode is an "anchor" that should never be deleted.

    Anchor episodes are protected from ALL cleanup operations:
    - Grace period cleanup (watched/unwatched)
    - Keep rule cleanup (seasons/episodes)
    - Manual unmonitor operations

    NOTE: pass check_always_have=False from dormant cleanup - dormant
    intentionally bypasses always_have expressions. keep_pilot is checked
    separately below and is NOT bypassed: it's a permanent breadcrumb that
    survives even dormant cleanup, by design. If you want a rule where
    dormant removes a series completely, leave keep_pilot off and don't
    set always_have on it.

    Modifier semantics for always_have:
      no modifier : always anchor if expression matches (original behaviour)
      -  only     : never anchor (grabbed but fully subject to grace/keep)
      +  only     : always anchor if expression matches (same as no modifier)
      +- combined : anchor only while the season is still in 'held' state;
                    once activation fires the episode becomes deletable

    For sequential mode (eN+ without s prefix) the matching is done against
    the activation_seasons state rather than is_protected_by_expression.
    """
    season = episode.get('seasonNumber')
    episode_num = episode.get('episodeNumber')

    is_pilot = (season == 1 and episode_num == 1)

    if series_id is not None:
        config = load_config()
        series_id_str = str(series_id)
        rule = next(
            (rule_data for rule_data in config.get('rules', {}).values()
             if series_id_str in rule_data.get('series', {})),
            None
        )

        if rule:
            # keep_pilot: protect S01E01
            if is_pilot and rule.get('keep_pilot', False):
                return True

            # always_have expression (skipped for dormant cleanup)
            if check_always_have:
                always_have = rule.get('always_have', '')
                if not always_have:
                    return False

                parsed = parse_always_have(always_have)
                has_plus = parsed['has_plus']
                has_minus = parsed['has_minus']
                has_c = parsed['has_c']
                is_sequential = parsed['is_sequential']
                activation_ep = parsed['activation_ep']
                base = parsed['base']

                # 'c' (current season) token: never anchor, regardless of +/- (#102) -
                # Grace/Keep must be free to clean it up if it's never watched, so a
                # newer season can take its place. Checked before the -only-modifier
                # case below since 'c' doesn't need a literal '-' to get this behavior.
                if has_c:
                    return False

                # - only modifier: never anchor regardless of expression match
                if has_minus and not has_plus:
                    return False

                # Get activation state for this season
                series_data = rule.get('series', {}).get(series_id_str, {})
                activation_seasons = series_data.get('activation_seasons', {})
                season_state = activation_seasons.get(str(season))

                if has_plus and has_minus:
                    # +- : anchor only while season is in held state
                    if season_state != 'held':
                        return False
                    # Falls through to expression check below

                # Check if this episode matches the expression
                if is_sequential and activation_ep is not None:
                    # Sequential mode: anchor if this is the activation ep
                    # AND the season appears in activation_seasons (was grabbed)
                    if episode_num == activation_ep and season_state is not None:
                        return True
                else:
                    if is_protected_by_expression(season, episode_num, base):
                        return True

    return False


def _get_episode_file_info(series_id):
    """Bulk-fetch episode file size + path for a series, keyed by episodeFileId.

    Size is used for display in the pending-deletions queue; path is used to
    match an incoming "this file is free now" webhook (episeerr#120) to a
    queued episode. Best-effort, returns {} on any failure rather than
    blocking deletion/queueing.
    """
    try:
        headers = {'X-Api-Key': SONARR_API_KEY}
        response = http.get(f"{SONARR_URL}/api/v3/episodefile?seriesId={series_id}", headers=headers, timeout=10)
        if not response.ok:
            return {}
        return {f['id']: {'size': f.get('size', 0), 'path': f.get('path')} for f in response.json()}
    except Exception:
        return {}


def _filter_shared_file_episodes(episodes, all_episodes, logger_):
    """Multi-episode-file protection (episeerr#120): a season-pack import, a
    native double-episode release, or anything added outside episeerr's own
    get-logic can leave two Sonarr episodes pointing at the same
    episodeFileId. Deleting that file for one episode destroys the other's
    content too. Drop any episode whose file is still referenced by a
    sibling episode that isn't also in this batch, rather than deleting a
    file a still-ineligible sibling depends on.

    Returns (survivors, skipped), where skipped is a list of
    {'episode': ..., 'shared_with': ...} dicts (full episode dicts) for
    logging/UI reporting.
    """
    if not all_episodes:
        return episodes, []

    to_delete_ids = {ep['id'] for ep in episodes if ep.get('id') is not None}
    siblings_by_file = {}
    for ep in all_episodes:
        file_id = ep.get('episodeFileId')
        if file_id:
            siblings_by_file.setdefault(file_id, []).append(ep)

    survivors = []
    skipped = []
    for ep in episodes:
        file_id = ep.get('episodeFileId')
        blockers = [
            sib for sib in siblings_by_file.get(file_id, [])
            if sib.get('id') not in to_delete_ids
        ] if file_id else []
        if blockers:
            blocker = blockers[0]
            logger_.info(
                f"⏭️ Skipping delete of file {file_id}: shared by "
                f"S{blocker.get('seasonNumber')}E{blocker.get('episodeNumber')}, not yet eligible"
            )
            skipped.append({'episode': ep, 'shared_with': blocker})
        else:
            survivors.append(ep)
    return survivors, skipped


def _drop_deleted_from_pending(episodes, deleted_file_ids):
    """A live delete makes any queued (dry-run era) entry for the same episode
    stale - remove it so the Pending Deletions page doesn't keep showing it
    (episeerr#106)."""
    if not deleted_file_ids:
        return
    try:
        from pending_deletions import remove_episodes_from_pending
        remove_episodes_from_pending(
            ep.get('id') for ep in episodes if ep.get('episodeFileId') in deleted_file_ids
        )
    except Exception as e:
        logger.warning(f"Could not update pending deletions after live delete: {e}")


def _queue_or_delete_episodes(episodes, series_id, series_title, is_dry_run, reason,
                               rule_name=None, date_source=None, date_value=None,
                               all_episodes=None, logger_=logger):
    """Shared core for delete_episodes_immediately (Keep rule, real-time) and
    delete_episodes_in_sonarr_with_logging (Grace/Dormant, periodic cleanup):
    multi-episode-file protection, then either queue for approval (dry run)
    or delete live in Sonarr.

    Returns {'queued_ids', 'deleted_ids', 'failed_ids', 'skipped'} so callers
    (notably approve_deletions, which must not drop a skipped episode from
    the pending queue) can tell what actually happened.
    """
    result = {'queued_ids': [], 'deleted_ids': [], 'failed_ids': [], 'skipped': []}
    if not episodes:
        return result

    if all_episodes is None:
        all_episodes = fetch_all_episodes(series_id)

    episodes, result['skipped'] = _filter_shared_file_episodes(episodes, all_episodes, logger_)
    if not episodes:
        return result

    if is_dry_run:
        from pending_deletions import queue_deletion

        file_info = _get_episode_file_info(series_id)

        for ep in episodes:
            episode_file_id = ep.get('episodeFileId')
            info = file_info.get(episode_file_id, {})
            try:
                season_num = ep.get('seasonNumber')
                episode_num = ep.get('episodeNumber')
                queue_deletion(
                    series_id=series_id,
                    series_title=series_title,
                    season_number=season_num,
                    episode_number=episode_num,
                    episode_id=ep.get('id'),
                    episode_title=ep.get('title') or f"S{season_num}E{episode_num}",
                    episode_file_id=episode_file_id,
                    reason=reason,
                    date_source=date_source or "Webhook",
                    date_value=date_value or datetime.now(timezone.utc).strftime('%Y-%m-%d'),
                    rule_name=rule_name or "Unknown",
                    file_size=info.get('size', 0),
                    file_path=info.get('path')
                )
                result['queued_ids'].append(ep.get('id'))
            except Exception as e:
                logger_.error(f"Error queueing episode file {episode_file_id}: {str(e)}")

        logger_.info(f"✅ Queued {len(result['queued_ids'])} episodes for approval ({reason})")
        return result

    # LIVE DELETION
    episode_file_ids = [ep['episodeFileId'] for ep in episodes if ep.get('episodeFileId')]
    logger_.info(f"🗑️ DELETING: {len(episode_file_ids)} episode files from {series_title} - {reason}")

    headers = {'X-Api-Key': SONARR_API_KEY}
    failed_deletes = []
    deleted_file_ids = set()

    for episode_file_id in episode_file_ids:
        try:
            url = f"{SONARR_URL}/api/v3/episodeFile/{episode_file_id}"
            response = http.delete(url, headers=headers)
            response.raise_for_status()
            deleted_file_ids.add(episode_file_id)
            logger_.info(f"✅ Deleted episode file ID: {episode_file_id}")
        except Exception as err:
            failed_deletes.append(episode_file_id)
            logger_.error(f"❌ Failed to delete episode file {episode_file_id}: {err}")

    result['deleted_ids'] = [ep['id'] for ep in episodes if ep.get('episodeFileId') in deleted_file_ids]
    result['failed_ids'] = [ep['id'] for ep in episodes if ep.get('episodeFileId') in failed_deletes]

    _drop_deleted_from_pending(episodes, deleted_file_ids)
    logger_.info(f"📊 Deletion summary: {len(deleted_file_ids)} successful, {len(failed_deletes)} failed")
    if failed_deletes:
        logger_.error(f"❌ Failed deletes: {failed_deletes}")

    return result


def delete_episodes_immediately(episodes, series_id, series_title, reason="Keep Rule", rule_dry_run=False,
                                 rule_name=None, force=False, all_episodes=None):
    """
    Direct deletion for Keep rule - real-time webhook cleanup.
    Respects BOTH global dry_run_mode AND rule-level dry_run (either triggers queue),
    unless force=True (used when approving from the pending-deletions queue, where
    the human has already explicitly confirmed and both dry-run flags must be
    bypassed entirely — not just the rule-level one).
    Used by: process_episodes_for_webhook() for real-time Keep rule deletions.

    `episodes` is a list of Sonarr episode dicts (as returned by fetch_all_episodes),
    each needing at least: id, episodeFileId, seasonNumber, episodeNumber, title.
    Passing these through directly (instead of re-deriving them from Sonarr's
    episodefile.episodeIds, which isn't reliably populated) is what makes dry-run
    queueing actually work.

    Returns the dict _queue_or_delete_episodes produces (see its docstring).
    """
    if not episodes:
        return {'queued_ids': [], 'deleted_ids': [], 'failed_ids': [], 'skipped': []}

    if force:
        is_dry_run = False
    else:
        global_settings = load_global_settings()
        global_dry_run = global_settings.get('dry_run_mode', False)
        is_dry_run = global_dry_run or rule_dry_run

    return _queue_or_delete_episodes(
        episodes, series_id, series_title, is_dry_run, reason,
        rule_name=rule_name, all_episodes=all_episodes, logger_=logger
    )


def delete_episodes_in_sonarr_with_logging(
    episodes,
    series_id,
    rule_dry_run,  # Renamed from is_dry_run for clarity
    series_title,
    reason=None,
    date_source=None,
    date_value=None,
    rule_name=None,
    all_episodes=None):
    """
    Delete episodes with approval queue for Grace/Dormant cleanup.
    Respects BOTH global dry_run_mode AND rule-level dry_run (either triggers queue).

    Args:
        episodes: List of Sonarr episode dicts (id, episodeFileId, seasonNumber,
            episodeNumber, title) to delete. Passed through directly instead of
            re-derived from Sonarr's episodefile.episodeIds, which isn't reliably
            populated and previously caused every episode to be silently skipped.
        series_id: Sonarr series ID
        rule_dry_run: Rule-level dry_run setting (from rule config)
        series_title: Name of the series
        reason: Explanation for deletion (e.g., "Grace Period - Watched (10 days)")
        date_source: Where the date came from (e.g., "Tautulli", "Sonarr")
        date_value: The date used in decision (e.g., "2025-06-21")
        rule_name: Name of the rule triggering deletion

    Returns the dict _queue_or_delete_episodes produces (see its docstring).
    """
    if not episodes:
        return {'queued_ids': [], 'deleted_ids': [], 'failed_ids': [], 'skipped': []}

    global_settings = load_global_settings()
    global_dry_run = global_settings.get('dry_run_mode', False)
    is_dry_run = global_dry_run or rule_dry_run

    return _queue_or_delete_episodes(
        episodes, series_id, series_title, is_dry_run, reason or "Cleanup",
        rule_name=rule_name, date_source=date_source, date_value=date_value,
        all_episodes=all_episodes, logger_=cleanup_logger
    )



# ============================================================================
# CLEANUP FUNCTIONS - Your new simplified 3-function system
# ============================================================================

def _fetch_sonarr_series_lookup():
    """Fetch the full Sonarr series list once. Shared by run_unified_cleanup
    and the three cleanup phases so a single cleanup cycle doesn't issue a
    separate GET /api/v3/series per phase. Returns (all_series, series_lookup).
    """
    headers = {'X-Api-Key': SONARR_API_KEY}
    response = http.get(f"{SONARR_URL}/api/v3/series", headers=headers)
    all_series = response.json() if response.ok else []
    return all_series, {s['id']: s for s in all_series}


def _scan_grace_candidates(config, series_lookup, current_time, day_field, global_dry_run):
    """
    Shared Phase 1 for grace_watched/grace_unwatched cleanup: find every
    series whose rule has `day_field` ('grace_watched' or 'grace_unwatched')
    set and whose days-since-activity exceeds it. Skips series already
    flagged grace_cleaned (see the grace_cleaned coupling note in
    run_grace_watched_cleanup). Returns an unsorted list of candidate dicts;
    callers sort by days_since_activity before Phase 2 processing.
    """
    candidates = []
    for rule_name, rule in config['rules'].items():
        day_threshold = rule.get(day_field)
        if not day_threshold:
            continue

        cleanup_logger.info(f"📋 Rule '{rule_name}': {day_field}={day_threshold}d")

        rule_dry_run = rule.get('dry_run', False)
        if global_dry_run:
            is_dry_run = True
            cleanup_logger.info(f"   🛡️ Global dry run enforced")
        else:
            is_dry_run = rule_dry_run

        series_dict = rule.get('series', {})
        for series_id_str, series_data in series_dict.items():
            try:
                series_id = int(series_id_str)
                series_info = series_lookup.get(series_id)
                if not series_info:
                    continue

                series_title = series_info['title']

                # grace_cleaned is a shared flag: only run_grace_unwatched_cleanup
                # ever sets it (once a bookmark episode is established), but both
                # grace tiers skip on it here as a pure efficiency short-circuit.
                # It's not required for correctness on the watched side - watched
                # cleanup is naturally idempotent once only 1 watched episode is
                # left (see the len(watched_episodes) > 1 check below) - it just
                # avoids redoing the activity-date lookup/episode fetch every
                # cycle once a series has fully settled.
                if isinstance(series_data, dict) and series_data.get('grace_cleaned', False):
                    cleanup_logger.debug(f"⏭️ {series_title}: Already cleaned, skipping")
                    continue

                result = get_activity_date_with_hierarchy(series_id, series_title, return_complete=True)
                if isinstance(result, tuple) and len(result) == 3:
                    activity_date, last_season, last_episode = result
                else:
                    activity_date = result
                    last_season, last_episode = 1, 1

                if not activity_date:
                    cleanup_logger.debug(f"⏭️ {series_title}: No activity date, skipping")
                    continue

                days_since_activity = (current_time - activity_date) / (24 * 60 * 60)

                if days_since_activity > day_threshold:
                    candidates.append({
                        'rule_name': rule_name,
                        'day_threshold': day_threshold,
                        'is_dry_run': is_dry_run,
                        'series_id': series_id,
                        'series_title': series_title,
                        'series_data': series_data,
                        'activity_date': activity_date,
                        'last_season': last_season,
                        'last_episode': last_episode,
                        'days_since_activity': days_since_activity,
                    })
                else:
                    cleanup_logger.debug(f"🛡️ {series_title}: Protected - {days_since_activity:.1f}d since activity")

            except (ValueError, TypeError) as e:
                cleanup_logger.error(f"Error processing series {series_id_str}: {str(e)}")
                continue

    return candidates


def _scan_grace_preview(config, series_lookup, current_time):
    """
    Read-only preview for the Feeds "leaving soon" event. Unlike
    _scan_grace_candidates(), which only returns series already past their
    threshold, this returns every series under a rule with a
    grace_watched/grace_unwatched/dormant_days threshold set, with how many
    days remain until that threshold (negative once past it, i.e. already
    eligible). The feed wants advance warning, not just the trigger moment.

    This is series-level advance notice, not the actual cleanup decision -
    it doesn't apply per-episode always_have protection the way the real
    cleanup cycle does, so a flagged episode may still end up protected when
    cleanup actually runs. Never call this expecting cleanup-accurate
    results; it's a heads-up, not a dry run.
    """
    previews = []
    for rule_name, rule in config['rules'].items():
        active_thresholds = {
            day_field: rule.get(day_field)
            for day_field in ('grace_watched', 'grace_unwatched', 'dormant_days')
            if rule.get(day_field)
        }
        if not active_thresholds:
            continue

        series_dict = rule.get('series', {})
        for series_id_str, series_data in series_dict.items():
            try:
                series_id = int(series_id_str)
                series_info = series_lookup.get(series_id)
                if not series_info:
                    continue
                series_title = series_info['title']

                result = get_activity_date_with_hierarchy(series_id, series_title, return_complete=True)
                if isinstance(result, tuple) and len(result) == 3:
                    activity_date, _, _ = result
                else:
                    activity_date = result
                if not activity_date:
                    continue

                days_since_activity = (current_time - activity_date) / (24 * 60 * 60)

                for day_field, day_threshold in active_thresholds.items():
                    previews.append({
                        'rule_name': rule_name,
                        'day_field': day_field,
                        'day_threshold': day_threshold,
                        'series_id': series_id,
                        'series_title': series_title,
                        'days_since_activity': days_since_activity,
                        'days_remaining': day_threshold - days_since_activity,
                    })
            except (ValueError, TypeError):
                continue

    return previews


def run_grace_watched_cleanup(series_lookup=None):
    """
    Grace Watched Cleanup - Keep last watched episode as reference point.

    NEW BEHAVIOR:
    - Deletes all watched episodes EXCEPT the last one
    - Last watched episode = reference point to catch up from
    - Does NOT apply Get rule (that's only for watch webhooks)
    - Does NOT update activity_date (preserves real watch timestamp)

    When a global storage gate (global_storage_min_gb) is configured, eligible
    series are processed oldest-inactivity-first and processing stops as soon
    as free space clears the threshold - same incremental behavior as dormant
    cleanup, so this tier only deletes as much as the gate actually needs.
    """
    try:
        cleanup_logger.info("🟡 GRACE WATCHED CLEANUP: Checking inactive series")

        config = load_config()
        global_settings = load_global_settings()

        # MASTER SAFETY SWITCH
        global_dry_run_config = global_settings.get('dry_run_mode', False)
        global_dry_run_env = os.getenv('CLEANUP_DRY_RUN', 'false').lower() == 'true'
        global_dry_run = global_dry_run_config or global_dry_run_env

        if global_dry_run:
            cleanup_logger.info("🛡️ Global dry run mode ENABLED - all deletions will be queued for approval")

        storage_min_gb = global_settings.get('global_storage_min_gb')

        total_deleted = 0
        if series_lookup is None:
            _, series_lookup = _fetch_sonarr_series_lookup()
        current_time = int(time.time())

        # ── Phase 1: find every series past its grace_watched threshold ────
        candidates = _scan_grace_candidates(config, series_lookup, current_time, 'grace_watched', global_dry_run)

        # ── Phase 2: process oldest-inactivity-first, honoring the storage
        # gate incrementally so this tier only deletes as much as it needs ──
        candidates.sort(key=lambda c: c['days_since_activity'], reverse=True)

        for candidate in candidates:
            if storage_min_gb and not candidate['is_dry_run']:
                current_disk = get_sonarr_disk_space()
                if current_disk and current_disk['free_space_gb'] >= storage_min_gb:
                    cleanup_logger.info("🎯 Storage target reached - stopping grace watched cleanup")
                    break

            series_id = candidate['series_id']
            series_title = candidate['series_title']
            rule_name = candidate['rule_name']
            grace_watched_days = candidate['day_threshold']
            is_dry_run = candidate['is_dry_run']
            activity_date = candidate['activity_date']
            last_season = candidate['last_season']
            last_episode = candidate['last_episode']
            days_since_activity = candidate['days_since_activity']

            cleanup_logger.info(f"🟡 {series_title}: Inactive {days_since_activity:.1f}d > {grace_watched_days}d")
            cleanup_logger.info(f"   📺 Last watched: S{last_season}E{last_episode}")

            # Get all episodes
            all_episodes = fetch_all_episodes(series_id)

            # Find watched episodes
            watched_episodes = []
            for episode in all_episodes:
                if not episode.get('hasFile'):
                    continue
                season_num = episode.get('seasonNumber', 0)
                episode_num = episode.get('episodeNumber', 0)

                if (season_num < last_season or
                        (season_num == last_season and episode_num <= last_episode)):
                    watched_episodes.append(episode)

            # Sort by season/episode
            watched_episodes.sort(key=lambda ep: (ep['seasonNumber'], ep['episodeNumber']))

            if len(watched_episodes) > 1:
                # Keep last watched, delete rest
                keep_episode = watched_episodes[-1]
                delete_episodes = watched_episodes[:-1]

                # Filter out anchor episodes (S01E01)
                delete_episodes = [ep for ep in delete_episodes if not is_anchor_episode(ep, series_id)]

                episodes_with_files = [ep for ep in delete_episodes if ep.get('episodeFileId')]

                if episodes_with_files:
                    cleanup_logger.info(f"   📊 Deleting {len(episodes_with_files)} old watched episodes")
                    cleanup_logger.info(f"   🔖 Keeping S{keep_episode['seasonNumber']}E{keep_episode['episodeNumber']} as reference")

                    from datetime import datetime
                    activity_date_str = datetime.fromtimestamp(activity_date).strftime('%Y-%m-%d')

                    delete_episodes_in_sonarr_with_logging(
                        episodes_with_files,
                        series_id,
                        is_dry_run,
                        series_title,
                        reason=f"Grace Watched ({grace_watched_days}d) - Keep Last Watched",
                        date_source="Last Activity",
                        date_value=activity_date_str,
                        rule_name=rule_name,
                        all_episodes=all_episodes
                    )
                    total_deleted += len(episodes_with_files)
            elif len(watched_episodes) == 1:
                cleanup_logger.info("   🔖 Only 1 watched episode - keeping as reference")
            else:
                cleanup_logger.info("   ⏭️ No watched episodes to delete")

            # Mark as cleaned (unwatched cleanup will verify bookmark exists)
            # Don't mark here - let unwatched cleanup decide

        cleanup_logger.info(f"🟡 Grace watched cleanup: Deleted {total_deleted} episodes")
        return total_deleted

    except Exception as e:
        cleanup_logger.error(f"Error in grace_watched cleanup: {str(e)}")
        return 0


# ==============================================================================
# REPLACE run_grace_unwatched_cleanup() WITH THIS
# ==============================================================================

def run_grace_unwatched_cleanup(series_lookup=None):
    """
    Grace Unwatched Cleanup - Keep first unwatched as bookmark.

    NEW BEHAVIOR:
    - Keeps first unwatched episode (after last watched) as bookmark
    - Deletes all other unwatched episodes
    - Marks series as cleaned if bookmark exists
    - Keeps checking if no next episode exists yet (waits for grab webhook)

    When a global storage gate (global_storage_min_gb) is configured, eligible
    series are processed oldest-inactivity-first and processing stops as soon
    as free space clears the threshold - same incremental behavior as dormant
    cleanup, so this tier only deletes as much as the gate actually needs.
    """
    try:
        cleanup_logger.info("⏰ GRACE UNWATCHED CLEANUP: Checking inactive series")

        config = load_config()
        global_settings = load_global_settings()

        # MASTER SAFETY SWITCH
        global_dry_run_config = global_settings.get('dry_run_mode', False)
        global_dry_run_env = os.getenv('CLEANUP_DRY_RUN', 'false').lower() == 'true'
        global_dry_run = global_dry_run_config or global_dry_run_env

        if global_dry_run:
            cleanup_logger.info("🛡️ Global dry run mode ENABLED - all deletions will be queued for approval")

        storage_min_gb = global_settings.get('global_storage_min_gb')

        total_deleted = 0
        if series_lookup is None:
            _, series_lookup = _fetch_sonarr_series_lookup()
        current_time = int(time.time())

        # ── Phase 1: find every series past its grace_unwatched threshold ──
        candidates = _scan_grace_candidates(config, series_lookup, current_time, 'grace_unwatched', global_dry_run)

        # ── Phase 2: process oldest-inactivity-first, honoring the storage
        # gate incrementally so this tier only deletes as much as it needs ──
        candidates.sort(key=lambda c: c['days_since_activity'], reverse=True)

        for candidate in candidates:
            if storage_min_gb and not candidate['is_dry_run']:
                current_disk = get_sonarr_disk_space()
                if current_disk and current_disk['free_space_gb'] >= storage_min_gb:
                    cleanup_logger.info("🎯 Storage target reached - stopping grace unwatched cleanup")
                    break

            series_id = candidate['series_id']
            series_title = candidate['series_title']
            series_data = candidate['series_data']
            rule_name = candidate['rule_name']
            grace_unwatched_days = candidate['day_threshold']
            is_dry_run = candidate['is_dry_run']
            activity_date = candidate['activity_date']
            last_season = candidate['last_season']
            last_episode = candidate['last_episode']
            days_since_activity = candidate['days_since_activity']

            cleanup_logger.info(f"⏰ {series_title}: Inactive {days_since_activity:.1f}d > {grace_unwatched_days}d")
            cleanup_logger.info(f"   📺 Last watched: S{last_season}E{last_episode}")

            # Get all episodes
            all_episodes = fetch_all_episodes(series_id)

            # Find unwatched episodes (AFTER last watched)
            unwatched_episodes = []
            for episode in all_episodes:
                if not episode.get('hasFile'):
                    continue
                season_num = episode.get('seasonNumber', 0)
                episode_num = episode.get('episodeNumber', 0)

                if (season_num > last_season or
                        (season_num == last_season and episode_num > last_episode)):
                    unwatched_episodes.append(episode)

            # Sort by season/episode
            unwatched_episodes.sort(key=lambda ep: (ep['seasonNumber'], ep['episodeNumber']))

            if len(unwatched_episodes) > 1:
                # Keep first unwatched, delete rest
                bookmark_episode = unwatched_episodes[0]
                delete_episodes = unwatched_episodes[1:]

                # Filter out anchor episodes (S01E01)
                delete_episodes = [ep for ep in delete_episodes if not is_anchor_episode(ep, series_id)]

                episodes_with_files = [ep for ep in delete_episodes if ep.get('episodeFileId')]

                if episodes_with_files:
                    cleanup_logger.info(f"   📊 Deleting {len(episodes_with_files)} extra unwatched episodes")
                    cleanup_logger.info(f"   🔖 Keeping S{bookmark_episode['seasonNumber']}E{bookmark_episode['episodeNumber']} as bookmark")

                    from datetime import datetime
                    activity_date_str = datetime.fromtimestamp(activity_date).strftime('%Y-%m-%d')

                    delete_episodes_in_sonarr_with_logging(
                        episodes_with_files,
                        series_id,
                        is_dry_run,
                        series_title,
                        reason=f"Grace Unwatched ({grace_unwatched_days}d) - Keep First Unwatched",
                        date_source="Last Activity",
                        date_value=activity_date_str,
                        rule_name=rule_name,
                        all_episodes=all_episodes
                    )
                    total_deleted += len(episodes_with_files)

                # Mark as cleaned - has bookmark
                if isinstance(series_data, dict):
                    series_data['grace_cleaned'] = True
                    save_config(config)
                    cleanup_logger.info("   ✅ Bookmark established - marked as cleaned")

            elif len(unwatched_episodes) == 1:
                cleanup_logger.info("   🔖 Has 1 unwatched episode as bookmark")
                # Mark as cleaned - already has bookmark
                if isinstance(series_data, dict):
                    series_data['grace_cleaned'] = True
                    save_config(config)
                    cleanup_logger.info("   ✅ Bookmark exists - marked as cleaned")

            else:
                cleanup_logger.info("   ⏭️ No unwatched episodes - waiting for next episode")
                cleanup_logger.info("   🔄 Will keep checking until grab webhook")
                # DON'T mark as cleaned - keep checking

        cleanup_logger.info(f"⏰ Grace unwatched cleanup: Deleted {total_deleted} episodes")
        return total_deleted

    except Exception as e:
        cleanup_logger.error(f"Error in grace_unwatched cleanup: {str(e)}")
        return 0
    

# UPDATED DORMANT CLEANUP WITH MASTER SAFETY SWITCH
# Matches the same safety logic as grace watched/unwatched

def _ensure_series_monitored(series_id, headers, series_title=None):
    """Ensure the series itself is monitored in Sonarr.

    A monitored episode under an unmonitored series is an inconsistent state
    that Sonarr allows but that also silently hides the show from any
    calendar-based "upcoming" view (Xadarr's Upcoming row, notably) — those
    filter on series.monitored regardless of episode-level state. Caught
    live: Tires, The Gentlemen, and The Rookie all had series.monitored=False
    despite Sonarr status='continuing', while every other successfully
    surfaced premiere had series.monitored=True — leftover inconsistency
    from how each show was originally added, not anything this reconciler
    caused, but worth correcting the moment it catches a premiere for that
    series so the show doesn't stay invisible.
    """
    try:
        sr = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers, timeout=10)
        if not sr.ok:
            return
        series = sr.json()
        if series.get('monitored', True):
            return
        series['monitored'] = True
        put_resp = http.put(
            f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers, json=series, timeout=10
        )
        if put_resp.ok:
            cleanup_logger.info(
                f"  📡 Series-level monitor restored for "
                f"'{series_title or series.get('title', series_id)}' — was unmonitored "
                f"despite a caught premiere, which hid it from calendar-based upcoming views"
            )
    except Exception as e:
        cleanup_logger.debug(f"Could not ensure series monitored for {series_id}: {e}")


def _query_catalog_watched_from_integrations(series_id, series_title):
    """Ask every enabled integration that supports it (episeerr#120 -
    catalog tracking mode) for this one series' per-episode watched status,
    live, with no durable copy kept here - unlike grace/keep's forward-only
    activity bookmark, there is nothing for a missed webhook to leave stuck,
    and an episode marked watched directly in the player's own UI (not via
    playback) is picked up too, since this never relies on episeerr having
    seen a webhook for it at all.

    An episode counts as watched if ANY integration reports it so; when more
    than one reports the same episode, the most recent watched_at wins.
    Returns {(season, episode): watched_at_unix_ts}.
    """
    from integrations import get_all_integrations
    watched = {}
    for integration in get_all_integrations():
        query_fn = getattr(integration, 'get_catalog_watched_episodes', None)
        if not callable(query_fn):
            continue
        try:
            result = query_fn(series_title, series_id=series_id) or {}
        except Exception as e:
            cleanup_logger.warning(
                f"Catalog mode: {getattr(integration, 'display_name', integration.service_name)} "
                f"query failed for {series_title}: {e}"
            )
            continue
        for key, watched_at in result.items():
            if key not in watched or (watched_at or 0) > (watched[key] or 0):
                watched[key] = watched_at
    return watched


def run_catalog_cleanup(series_lookup=None):
    """
    Catalog Tracking Mode Cleanup (episeerr#120) - for shows watched non-
    sequentially (e.g. SNL), where there's no single "furthest episode
    reached" position for grace/keep to anchor to. Instead of trusting
    episeerr's own activity bookmark, this live-queries the configured media
    server(s) for this series' actual per-episode watched status every time
    it runs (see _query_catalog_watched_from_integrations).

    Only rules with tracking_mode='catalog' are considered here - sequential
    rules, and the existing grace/dormant/keep tiers, are entirely
    unaffected by this function's existence. always_have protection (e.g. a
    permanent `s1-49` season range for old SNL seasons) still applies
    exactly as it does for sequential rules. keep_type/keep_count don't
    apply in catalog mode - there's no "last watched position" for a
    sliding window to anchor to.
    """
    try:
        cleanup_logger.info("📺 CATALOG CLEANUP: Checking non-sequential-tracking series")

        config = load_config()
        global_settings = load_global_settings()
        global_dry_run_config = global_settings.get('dry_run_mode', False)
        global_dry_run_env = os.getenv('CLEANUP_DRY_RUN', 'false').lower() == 'true'
        global_dry_run = global_dry_run_config or global_dry_run_env

        if series_lookup is None:
            _, series_lookup = _fetch_sonarr_series_lookup()

        now = time.time()
        total_processed = 0

        for rule_name, rule in config.get('rules', {}).items():
            if rule.get('tracking_mode') != 'catalog':
                continue

            grace_days = rule.get('grace_watched')
            if not grace_days:
                # Catalog mode needs a watched-grace threshold to know when a
                # watched episode is actually eligible for cleanup - without
                # one there's nothing for this tier to act on.
                continue

            rule_dry_run = global_dry_run or rule.get('dry_run', False)

            for series_id_str in list(rule.get('series', {}).keys()):
                try:
                    series_id = int(series_id_str)
                except (TypeError, ValueError):
                    continue

                series_info = series_lookup.get(series_id)
                if not series_info:
                    continue
                series_title = series_info.get('title', f"Series {series_id}")

                watched = _query_catalog_watched_from_integrations(series_id, series_title)
                if not watched:
                    continue

                all_episodes = fetch_all_episodes(series_id)
                eligible = []
                for ep in all_episodes:
                    if not ep.get('hasFile') or not ep.get('episodeFileId'):
                        continue
                    key = (ep.get('seasonNumber'), ep.get('episodeNumber'))
                    watched_at = watched.get(key)
                    if watched_at is None:
                        continue
                    if (now - watched_at) / 86400 < grace_days:
                        continue
                    if is_anchor_episode(ep, series_id):
                        continue
                    eligible.append(ep)

                if not eligible:
                    continue

                cleanup_logger.info(f"📺 {series_title}: {len(eligible)} catalog-watched episode(s) past grace")
                result = delete_episodes_in_sonarr_with_logging(
                    eligible, series_id, rule_dry_run, series_title,
                    reason=f"Catalog Watched ({grace_days}d)",
                    date_source="Media server (live query)",
                    date_value=datetime.now(timezone.utc).strftime('%Y-%m-%d'),
                    rule_name=rule_name,
                    all_episodes=all_episodes
                )
                total_processed += len(result.get('deleted_ids', [])) + len(result.get('queued_ids', []))

        cleanup_logger.info(f"📺 Catalog cleanup: {total_processed} episodes processed")
        return total_processed

    except Exception as e:
        cleanup_logger.error(f"Error in catalog cleanup: {str(e)}")
        return 0


def run_dormant_cleanup(series_lookup=None):
    """
    Process dormant cleanup with optional storage gate and MASTER SAFETY SWITCH.
    
    NOTE: Dormant cleanup ALWAYS uses series-wide activity (not per-season),
    as it's meant to detect completely abandoned shows.
    
    MASTER SAFETY: Global dry_run_mode=true overrides all rule settings.
    """
    try:
        cleanup_logger.info("🔴 DORMANT CLEANUP: Checking abandoned series")
        
        config = load_config()
        global_settings = load_global_settings()
        
        # MASTER SAFETY SWITCH: Check global dry_run from config.json
        global_dry_run_config = global_settings.get('dry_run_mode', False)
        
        # Also check environment variable
        global_dry_run_env = os.getenv('CLEANUP_DRY_RUN', 'false').lower() == 'true'
        
        # If EITHER is true, enforce dry run globally
        global_dry_run = global_dry_run_config or global_dry_run_env
        
        if global_dry_run:
            cleanup_logger.info("🛡️ Global dry run mode ENABLED - all deletions will be queued for approval")
        
        # Check storage gate
        storage_min_gb = global_settings.get('global_storage_min_gb')
        if storage_min_gb:
            gate_open, _, gate_reason = check_global_storage_gate()
            if not gate_open:
                cleanup_logger.info(f"🔒 Storage gate CLOSED: {gate_reason}")
                return 0
            cleanup_logger.info(f"🔓 Storage gate OPEN: {gate_reason}")
        else:
            cleanup_logger.info("⏰ No storage gate - running scheduled dormant cleanup")
        
        # Get candidates
        candidates = []
        if series_lookup is None:
            _, series_lookup = _fetch_sonarr_series_lookup()
        current_time = int(time.time())
        
        for rule_name, rule in config['rules'].items():
            dormant_days = rule.get('dormant_days')
            if not dormant_days:
                continue
            
            cleanup_logger.info(f"📋 Rule '{rule_name}': dormant={dormant_days}d (always uses series-wide activity)")
            
            # Apply master safety switch
            rule_dry_run = rule.get('dry_run', False)
            if global_dry_run:
                is_dry_run = True  # Global override - ALWAYS dry run
                cleanup_logger.info(f"   🛡️ Global dry run enforced (rule setting ignored)")
            else:
                is_dry_run = rule_dry_run  # Use rule-specific setting
                if is_dry_run:
                    cleanup_logger.info(f"   🔍 Rule-level dry run enabled")
            
            series_dict = rule.get('series', {})
            for series_id_str, series_data in series_dict.items():
                try:
                    series_id = int(series_id_str)
                    series_info = series_lookup.get(series_id)
                    if not series_info:
                        continue
                    
                    # ALWAYS use series-wide activity for dormant (not per-season)
                    # This ensures we only delete shows that are completely abandoned
                    if isinstance(series_data, dict):
                        activity_date = series_data.get('activity_date')
                    else:
                        activity_date = None
                    
                    # Fallback to hierarchy if no config activity
                    if not activity_date:
                        activity_date = get_activity_date_with_hierarchy(series_id, series_info['title'])
                    
                    if not activity_date:
                        continue
                    
                    days_since_activity = (current_time - activity_date) / (24 * 60 * 60)
                    if days_since_activity > dormant_days:
                        all_episodes = fetch_all_episodes(series_id)
                        # Dormant cleanup bypasses always_have but still respects keep_pilot
                        deletable_episodes = [ep for ep in all_episodes if ep.get('hasFile') and ep.get('episodeFileId') and not is_anchor_episode(ep, series_id, check_always_have=False)]

                        if deletable_episodes:
                            candidates.append({
                                'series_id': series_id,
                                'title': series_info['title'],
                                'days_since_activity': days_since_activity,
                                'episodes': deletable_episodes,
                                'all_episodes': all_episodes,
                                'is_dry_run': is_dry_run,
                                'last_activity': activity_date,
                                'rule_name': rule_name
                            })
                            
                except (ValueError, TypeError):
                    continue
        
        # Process candidates
        processed_count = 0
        candidates.sort(key=lambda x: x['days_since_activity'], reverse=True)
        
        for candidate in candidates:
            # Check storage gate again if configured
            if storage_min_gb and not candidate['is_dry_run']:
                current_disk = get_sonarr_disk_space()
                if current_disk and current_disk['free_space_gb'] >= storage_min_gb:
                    cleanup_logger.info(f"🎯 Storage target reached")
                    break
            
            cleanup_logger.info(f"🔴 {candidate['title']}: Dormant for {candidate['days_since_activity']:.1f} days")
            from datetime import datetime
            
            # Format the last activity date
            if candidate.get('last_activity'):
                activity_date = datetime.fromtimestamp(candidate['last_activity']).strftime('%Y-%m-%d')
                date_source = "Tautulli"
            else:
                activity_date = "Unknown"
                date_source = "No Activity Data"
            
            delete_episodes_in_sonarr_with_logging(
                candidate['episodes'],
                candidate['series_id'],
                candidate['is_dry_run'],
                candidate['title'],
                reason=f"Dormant Series ({candidate['days_since_activity']:.1f} days inactive)",
                date_source=date_source,
                date_value=activity_date,
                rule_name=candidate.get('rule_name', 'dormant'),
                all_episodes=candidate.get('all_episodes')
            )
            processed_count += 1
        
        cleanup_logger.info(f"🔴 Dormant cleanup: Processed {processed_count} series")
        return processed_count
        
    except Exception as e:
        cleanup_logger.error(f"Error in dormant cleanup: {str(e)}")
        return 0



def get_sonarr_disk_space():
    """Get disk space information from Sonarr."""
    try:
        headers = {'X-Api-Key': SONARR_API_KEY}
        response = http.get(f"{SONARR_URL}/api/v3/diskspace", headers=headers)
        if response.ok:
            diskspace_data = response.json()
            
            if diskspace_data:
                main_disk = max(diskspace_data, key=lambda x: x.get('totalSpace', 0))
                
                total_space_bytes = main_disk.get('totalSpace', 0)
                free_space_bytes = main_disk.get('freeSpace', 0)
                
                return {
                    'total_space_gb': round(total_space_bytes / (1024**3), 1),
                    'free_space_gb': round(free_space_bytes / (1024**3), 1),
                    'path': main_disk.get('path', 'Unknown')
                }
        return None
    except Exception as e:
        logger.error(f"Error getting disk space: {str(e)}")
        return None

def reconcile_future_seasons():
    """
    For every series managed by an Episeerr rule, identify Sonarr-auto-monitored
    seasons whose episodes are entirely in the future (or have no air date yet) and
    that are not already tracked in activation_seasons.  These are newly-announced
    seasons that Sonarr monitors automatically.

    Actions taken per future season:
      1. Unmonitor all currently-monitored episodes in that season.
      2. Re-apply the rule's always_have expression to that season (if present and
         not sequential mode) so the correct episodes end up monitored, and trigger
         a search for whatever gets (re-)monitored so it doesn't just wait on Sonarr's
         own RSS timing. Sequential mode (e1+) is left alone — the on-finale advance
         logic owns it. Rules with no always_have at all fall back to monitoring +
         searching just the season's premiere episode, so a plain episode-count rule
         still catches new seasons instead of leaving them unmonitored forever.
      3. Record the season in activation_seasons once handled ('held' for a +
         modifier, 'reconciled' for a plain always_have match, 'premiere_caught' for
         the no-always_have fallback) so it isn't reprocessed — and re-searched —
         every single day until it airs.

    A season is considered "future" when:
      - Every non-special episode either has a future air date or has no air date.
      - No episode in the season has a file (hasFile is False for all).
      - The season is not already present in activation_seasons.

    Seasons with any past air date or any downloaded file are left untouched —
    the user may have made intentional manual changes there.
    """
    from collections import defaultdict

    config = load_config()
    headers = {'X-Api-Key': SONARR_API_KEY}
    now = datetime.now(timezone.utc)
    config_changed = False
    reconciled_seasons = 0

    for rule_name, rule_data in config.get('rules', {}).items():
        always_have = rule_data.get('always_have', '')
        parsed_ah = parse_always_have(always_have) if always_have else None
        is_sequential = parsed_ah['is_sequential'] if parsed_ah else False

        # 'c' (current season) rules are deliberately not handled here - this
        # function's whole model is "pre-monitor an announced season ahead of
        # air date", but resolve_current_season() only ever points at a season
        # that has *already* aired, so there's nothing for a 'c' token to
        # correctly match yet while a season is still future. reconcile_premiere_swaps()
        # (cleanup Phase 0.6) owns the entire 'c' lifecycle instead, including
        # proactively monitoring/searching the newly-current season once it airs.
        if parsed_ah and parsed_ah['has_c']:
            continue

        for series_id_str, series_data in list(rule_data.get('series', {}).items()):
            series_id = int(series_id_str)
            activation_seasons = series_data.get('activation_seasons', {})

            try:
                resp = http.get(
                    f"{SONARR_URL}/api/v3/episode?seriesId={series_id}",
                    headers=headers
                )
                if not resp.ok:
                    cleanup_logger.warning(
                        f"Future season reconcile: cannot fetch episodes for series {series_id}"
                    )
                    continue

                all_episodes = resp.json()

                # Lazy-fetch series title only if we're going to log something
                _title_cache = {}

                def _series_title():
                    if series_id not in _title_cache:
                        try:
                            sr = http.get(
                                f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers
                            )
                            _title_cache[series_id] = sr.json().get('title', f"series:{series_id}") if sr.ok else f"series:{series_id}"
                        except Exception:
                            _title_cache[series_id] = f"series:{series_id}"
                    return _title_cache[series_id]

                # Group non-special episodes by season
                seasons_map = defaultdict(list)
                for ep in all_episodes:
                    sn = ep.get('seasonNumber', 0)
                    if sn > 0:
                        seasons_map[sn].append(ep)

                for season_num, eps in sorted(seasons_map.items()):
                    season_str = str(season_num)

                    # Already tracked by activation system — leave alone
                    if season_str in activation_seasons:
                        continue

                    # Classify season: future only if every episode is in the future
                    # and none have a downloaded file
                    is_future = True
                    for ep in eps:
                        if ep.get('hasFile', False):
                            is_future = False
                            break
                        air_str = ep.get('airDateUtc', '')
                        if air_str:
                            try:
                                air_dt = datetime.fromisoformat(
                                    air_str.replace('Z', '+00:00')
                                )
                                if air_dt < now:
                                    is_future = False
                                    break
                            except Exception:
                                pass  # Unparseable date — treat as "no date" (future)

                    if not is_future:
                        continue

                    # Step 1: unmonitor whatever Sonarr auto-monitored in this season.
                    # A season that's already fully unmonitored (Sonarr never touched
                    # it, or a previous run already did this step) still falls through
                    # to Step 2 below — it's not "nothing to fix" anymore now that Step 2
                    # has a no-always_have fallback of its own to catch the premiere.
                    monitored_ids = [ep['id'] for ep in eps if ep.get('monitored', False)]

                    # If this season is exactly the one the rule's own get-next
                    # tracking (last_season) would advance into, monitoring found
                    # here is normally that rule's own get-count logic doing its
                    # job — deferred to the webhook fired when the user finishes
                    # last_season's finale. But if they finished that finale
                    # already (before this season existed/aired), that webhook
                    # already fired months ago and is never coming again — same
                    # trap as a plain no-always_have rule with no last_season at
                    # all. Only defer when last_season is genuinely still in
                    # progress; otherwise fall through to the premiere catch below.
                    last_season = series_data.get('last_season')
                    if last_season is not None and season_num == last_season + 1:
                        last_episode = series_data.get('last_episode')
                        max_ep_in_last_season = max(
                            (e.get('episodeNumber', 0) for e in all_episodes
                             if e.get('seasonNumber') == last_season),
                            default=0
                        )
                        watched_through_finale = (
                            last_episode is not None
                            and max_ep_in_last_season > 0
                            and last_episode >= max_ep_in_last_season
                        )
                        if not watched_through_finale:
                            continue

                    if monitored_ids:
                        unmon_resp = http.put(
                            f"{SONARR_URL}/api/v3/episode/monitor",
                            headers=headers,
                            json={"episodeIds": monitored_ids, "monitored": False}
                        )
                        if not unmon_resp.ok:
                            cleanup_logger.error(
                                f"Future season reconcile: failed to unmonitor "
                                f"'{_series_title()}' S{season_num}: {unmon_resp.text}"
                            )
                            continue

                        cleanup_logger.info(
                            f"📅 Future season reconciled: '{_series_title()}' S{season_num} — "
                            f"unmonitored {len(monitored_ids)} Sonarr-auto-monitored episodes"
                        )
                        reconciled_seasons += 1

                    # Step 2: re-apply always_have expression to this season
                    # Sequential mode (e1+) is handled by the on-finale advance logic;
                    # skip it here to avoid grabbing ahead of schedule.
                    if parsed_ah and always_have and not is_sequential:
                        base = parsed_ah['base']
                        has_plus = parsed_ah['has_plus']

                        to_remonitor = [
                            ep['id'] for ep in eps
                            if is_protected_by_expression(
                                season_num, ep.get('episodeNumber', 0), base
                            )
                        ]

                        if to_remonitor:
                            mon_resp = http.put(
                                f"{SONARR_URL}/api/v3/episode/monitor",
                                headers=headers,
                                json={"episodeIds": to_remonitor, "monitored": True}
                            )
                            if mon_resp.ok:
                                cleanup_logger.info(
                                    f"  🔒 Always Have re-applied: '{_series_title()}' S{season_num} — "
                                    f"monitored {len(to_remonitor)} episodes ('{always_have}')"
                                )
                                search_resp = http.post(
                                    f"{SONARR_URL}/api/v3/command",
                                    headers=headers,
                                    json={"name": "EpisodeSearch", "episodeIds": to_remonitor}
                                )
                                if not search_resp.ok:
                                    cleanup_logger.error(
                                        f"  ✗ Search trigger failed for '{_series_title()}' "
                                        f"S{season_num}: {search_resp.text}"
                                    )
                                try:
                                    from notifications import send_notification
                                    notify_candidates = [e for e in eps if e['id'] in to_remonitor]
                                    notify_ep = min(notify_candidates, key=lambda e: e.get('episodeNumber', 0))
                                    send_notification(
                                        "episode_search_pending",
                                        series=_series_title(),
                                        season=season_num,
                                        episode=notify_ep.get('episodeNumber'),
                                        air_date=notify_ep.get('airDateUtc'),
                                        series_id=series_id
                                    )
                                except Exception as notify_err:
                                    cleanup_logger.debug(
                                        f"Could not send premiere-caught notification: {notify_err}"
                                    )
                                _ensure_series_monitored(series_id, headers, _series_title())
                                # Step 3: record this season as handled so tomorrow's run
                                # doesn't unmonitor-then-remonitor-then-research it again
                                # every single day until it airs. + modifier gets the
                                # existing 'held' state (consumed by is_anchor_episode);
                                # anything else just needs a marker to satisfy the
                                # activation_seasons guard at the top of this loop.
                                if 'activation_seasons' not in series_data:
                                    series_data['activation_seasons'] = {}
                                if has_plus:
                                    already_watched = series_data.get('activity_date') is not None
                                    if already_watched:
                                        cleanup_logger.info(
                                            f"  ↪ Series has watch history — treating S{season_num} as active"
                                        )
                                    else:
                                        series_data['activation_seasons'][season_str] = 'held'
                                        config_changed = True
                                        cleanup_logger.info(
                                            f"  🔒 Held state set: '{_series_title()}' S{season_num}"
                                        )
                                else:
                                    series_data['activation_seasons'][season_str] = 'reconciled'
                                    config_changed = True
                            else:
                                cleanup_logger.error(
                                    f"  ✗ Failed to re-apply always_have for "
                                    f"'{_series_title()}' S{season_num}: {mon_resp.text}"
                                )
                        # else: expression present but no match in this season (e.g. s1e1+ for S2)
                    elif is_sequential and always_have:
                        cleanup_logger.info(
                            f"  ↪ Sequential mode ('{always_have}'): S{season_num} left fully "
                            f"unmonitored — sequential advance will handle it on finale"
                        )
                    else:
                        # No always_have expression at all: still catch the season
                        # premiere by default. Without this, a plain episode-count
                        # rule (get_type: episodes, no always_have) has zero mechanism
                        # to ever pick a newly-announced/renewed season back up once
                        # Sonarr's auto-monitor is undone above — it stays unmonitored
                        # forever with no retry path.
                        premiere_ep = min(eps, key=lambda e: e.get('episodeNumber', 0))
                        mon_resp = http.put(
                            f"{SONARR_URL}/api/v3/episode/monitor",
                            headers=headers,
                            json={"episodeIds": [premiere_ep['id']], "monitored": True}
                        )
                        if mon_resp.ok:
                            cleanup_logger.info(
                                f"  🎬 Premiere caught: '{_series_title()}' "
                                f"S{season_num}E{premiere_ep.get('episodeNumber', '?')} monitored "
                                f"(rule '{rule_name}' has no always_have)"
                            )
                            search_resp = http.post(
                                f"{SONARR_URL}/api/v3/command",
                                headers=headers,
                                json={"name": "EpisodeSearch", "episodeIds": [premiere_ep['id']]}
                            )
                            if not search_resp.ok:
                                cleanup_logger.error(
                                    f"  ✗ Premiere search trigger failed for "
                                    f"'{_series_title()}' S{season_num}: {search_resp.text}"
                                )
                            # This path never goes through monitor_or_search_episodes
                            # (the webhook flow's notifier), so without this call a
                            # caught premiere is otherwise completely silent — nothing
                            # short of manually checking Sonarr would ever surface it.
                            try:
                                from notifications import send_notification
                                send_notification(
                                    "episode_search_pending",
                                    series=_series_title(),
                                    season=season_num,
                                    episode=premiere_ep.get('episodeNumber'),
                                    air_date=premiere_ep.get('airDateUtc'),
                                    series_id=series_id
                                )
                            except Exception as notify_err:
                                cleanup_logger.debug(
                                    f"Could not send premiere-caught notification: {notify_err}"
                                )
                            _ensure_series_monitored(series_id, headers, _series_title())
                            # Record as handled so this doesn't unmonitor/remonitor/
                            # research on a loop every day until the premiere airs.
                            if 'activation_seasons' not in series_data:
                                series_data['activation_seasons'] = {}
                            series_data['activation_seasons'][season_str] = 'premiere_caught'
                            config_changed = True
                            reconciled_seasons += 1
                        else:
                            cleanup_logger.error(
                                f"  ✗ Failed to monitor premiere for "
                                f"'{_series_title()}' S{season_num}: {mon_resp.text}"
                            )

            except Exception as e:
                cleanup_logger.error(
                    f"Future season reconcile error for series {series_id}: {e}",
                    exc_info=True
                )

    if config_changed:
        save_config(config)

    cleanup_logger.info(
        f"📅 Future season reconciliation complete: {reconciled_seasons} season(s) processed"
    )
    return reconciled_seasons


def reconcile_premiere_swaps():
    """
    For every series whose rule's always_have uses the 'c' (current season)
    token and is still in the pre-watch 'premiere_held' state, check whether a
    newer season's premiere has actually finished downloading. If so, evict the
    old (never-watched) held episode and grab+hold the new one instead (#102).

    Deliberately separate from reconcile_future_seasons(): that function only
    ever looks at seasons that haven't aired yet and stops once a season has
    been handled once. This needs the opposite timing - wait until the NEW
    season's premiere is confirmed on disk before touching the old one, so
    there's never a gap where neither is available (the swap is a replace,
    not a delete-then-wait). Runs every cleanup cycle; a series with nothing
    to do is a cheap no-op (one episode list fetch, no writes).
    """
    config = load_config()
    headers = {'X-Api-Key': SONARR_API_KEY}
    config_changed = False
    swapped = 0

    for rule_name, rule_data in config.get('rules', {}).items():
        always_have = rule_data.get('always_have', '')
        parsed_ah = parse_always_have(always_have) if always_have else None
        if not parsed_ah or not parsed_ah['has_c'] or parsed_ah['activation_ep'] is None:
            continue
        activation_ep = parsed_ah['activation_ep']

        for series_id_str, series_data in list(rule_data.get('series', {}).items()):
            activation_seasons = series_data.get('activation_seasons', {})
            held_season = next(
                (int(s) for s, state in activation_seasons.items() if state == 'premiere_held'),
                None
            )
            if held_season is None:
                continue  # nothing dangled for this series right now

            series_id = int(series_id_str)
            try:
                resp = http.get(
                    f"{SONARR_URL}/api/v3/episode?seriesId={series_id}",
                    headers=headers
                )
                if not resp.ok:
                    cleanup_logger.warning(
                        f"Premiere swap: cannot fetch episodes for series {series_id}"
                    )
                    continue

                all_episodes = resp.json()
                current_season = resolve_current_season(all_episodes)
                if current_season is None or current_season <= held_season:
                    continue  # nothing newer has actually aired yet

                new_ep = next(
                    (ep for ep in all_episodes
                     if ep['seasonNumber'] == current_season
                     and ep['episodeNumber'] == activation_ep),
                    None
                )
                if not new_ep:
                    continue  # doesn't exist in Sonarr yet - nothing to act on

                if not new_ep.get('hasFile', False):
                    # Newly current but not downloaded yet - get it moving, but
                    # don't touch the old one until this one is actually on disk
                    # (swapping on "newly aired" alone would open a gap with
                    # nothing available, which is exactly what #102 asked to
                    # avoid - reported in discussion #102 by Padde86: nothing
                    # was proactively monitoring/searching the new premiere,
                    # so hasFile could never become true on its own).
                    if not new_ep.get('monitored', False):
                        mon_resp = http.put(
                            f"{SONARR_URL}/api/v3/episode/monitor",
                            headers=headers,
                            json={"episodeIds": [new_ep['id']], "monitored": True}
                        )
                        if mon_resp.ok:
                            http.post(
                                f"{SONARR_URL}/api/v3/command",
                                headers=headers,
                                json={"name": "EpisodeSearch", "episodeIds": [new_ep['id']]}
                            )
                            cleanup_logger.info(
                                f"🔄 Premiere swap: new current season S{current_season} for "
                                f"series {series_id} not downloaded yet - monitored & searched, "
                                f"keeping S{held_season} until it's confirmed on disk"
                            )
                        else:
                            cleanup_logger.error(
                                f"Premiere swap: failed to monitor incoming S{current_season}E"
                                f"{activation_ep} for series {series_id}: {mon_resp.text}"
                            )
                    continue

                old_ep = next(
                    (ep for ep in all_episodes
                     if ep['seasonNumber'] == held_season
                     and ep['episodeNumber'] == activation_ep),
                    None
                )

                series_title = None
                try:
                    sr = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers)
                    series_title = sr.json().get('title') if sr.ok else None
                except Exception:
                    pass
                series_title = series_title or f"series:{series_id}"

                if old_ep and old_ep.get('hasFile', False):
                    delete_episodes_immediately(
                        [old_ep], series_id, series_title,
                        reason=f"Premiere swap: S{current_season} replaces S{held_season}",
                        rule_dry_run=rule_data.get('dry_run', False),
                        rule_name=rule_name,
                        all_episodes=all_episodes,
                    )
                elif old_ep:
                    unmonitor_episodes([old_ep['id']])

                mon_resp = http.put(
                    f"{SONARR_URL}/api/v3/episode/monitor",
                    headers=headers,
                    json={"episodeIds": [new_ep['id']], "monitored": True}
                )
                if not mon_resp.ok:
                    cleanup_logger.error(
                        f"Premiere swap: failed to monitor S{current_season}E{activation_ep} "
                        f"for '{series_title}': {mon_resp.text}"
                    )
                    continue

                del activation_seasons[str(held_season)]
                activation_seasons[str(current_season)] = 'premiere_held'
                series_data['activation_seasons'] = activation_seasons
                config_changed = True
                swapped += 1
                cleanup_logger.info(
                    f"🔄 Premiere swap: '{series_title}' S{held_season} → S{current_season} "
                    f"(always_have: '{always_have}')"
                )

            except Exception as e:
                cleanup_logger.error(
                    f"Premiere swap error for series {series_id}: {e}", exc_info=True
                )

    if config_changed:
        save_config(config)

    cleanup_logger.info(f"🔄 Premiere swap reconciliation complete: {swapped} swap(s)")
    return swapped


def run_unified_cleanup():
    """
    UNIFIED CLEANUP: Uses your 3 existing functions with smart storage logic

    LOGIC:
    - No storage gate → Always run all 3 functions (manual/scheduled)
    - Storage gate set → Only run if below threshold
    - Priority order: dormant → grace_watched → grace_unwatched
    - Stop when back above threshold
    """
    try:
        cleanup_logger.info("=" * 80)
        cleanup_logger.info("🚀 STARTING UNIFIED CLEANUP")
        
        global_settings = load_global_settings()
        storage_min_gb = global_settings.get('global_storage_min_gb')

        # Clear queue entries whose files are already gone (episeerr#106) -
        # before the storage gate, so it happens even when no cleanup is needed.
        try:
            from pending_deletions import prune_stale_pending_deletions
            pruned = prune_stale_pending_deletions(fetch_all_episodes)
            if pruned:
                cleanup_logger.info(f"🧹 Removed {pruned} stale pending deletion(s) - files already gone")
        except Exception as prune_err:
            cleanup_logger.warning(f"Could not prune pending deletions: {prune_err}")

        # Check storage gate
        if storage_min_gb:
            # Storage gate is SET - check if we need to clean
            current_disk = get_sonarr_disk_space()
            if not current_disk:
                cleanup_logger.error("❌ Cannot get disk space - aborting cleanup")
                return 0
            
            if current_disk['free_space_gb'] >= storage_min_gb:
                cleanup_logger.info(f"🔒 Storage gate CLOSED: {current_disk['free_space_gb']:.1f}GB >= {storage_min_gb}GB threshold")
                cleanup_logger.info("✅ No cleanup needed")
                return 0
            
            cleanup_logger.info(f"🔓 Storage gate OPEN: {current_disk['free_space_gb']:.1f}GB < {storage_min_gb}GB threshold")
            cleanup_logger.info(f"🎯 Target: Clean until back above {storage_min_gb}GB")
            storage_gated = True
        else:
            # No storage gate - always run
            cleanup_logger.info("⏰ No storage gate - running all cleanup functions")
            storage_gated = False

        # Fetch the Sonarr series list once and reuse it across every phase
        # below instead of each phase issuing its own GET /api/v3/series.
        all_series, series_lookup = _fetch_sonarr_series_lookup()

        # ==================== PHASE 0 - TAG RECONCILIATION ====================
        cleanup_logger.info("=" * 80)
        cleanup_logger.info("🏷️  Phase 0: Tag reconciliation (drift + orphaned)")
        try:
            from episeerr_utils import reconcile_series_drift
            config = load_config()

            known_ids = [
                int(sid)
                for rule_details in config['rules'].values()
                for sid in list(rule_details.get('series', {}).keys())
            ]
            config_series_ids = {
                sid
                for rule_details in config['rules'].values()
                for sid in rule_details.get('series', {}).keys()
            }
            orphaned_ids = [
                s['id'] for s in all_series
                if str(s['id']) not in config_series_ids
            ]

            reconciled = 0
            for series_id in known_ids + orphaned_ids:
                try:
                    _, changed = reconcile_series_drift(series_id, config, series_data=series_lookup.get(series_id))
                    if changed:
                        reconciled += 1
                except Exception as e:
                    cleanup_logger.error(f"   ✗ Error reconciling series {series_id}: {e}")

            if reconciled > 0:
                save_config(config)
                cleanup_logger.info(f"🏷️  Tag reconciliation: {reconciled} corrections made")
            else:
                cleanup_logger.info("🏷️  Tag reconciliation: All tags in sync")
                
        except Exception as e:
            cleanup_logger.error(f"❌ Error in tag reconciliation: {str(e)}")
        # ==================== END PHASE 0 ====================

        # ==================== PHASE 0.5 - FUTURE SEASON RECONCILIATION ====================
        cleanup_logger.info("=" * 80)
        cleanup_logger.info("📅 Phase 0.5: Future season reconciliation")
        try:
            reconcile_future_seasons()
        except Exception as e:
            cleanup_logger.error(f"❌ Error in future season reconciliation: {str(e)}")
        # ==================== END PHASE 0.5 ====================

        # ==================== PHASE 0.6 - PREMIERE SWAP RECONCILIATION ====================
        cleanup_logger.info("=" * 80)
        cleanup_logger.info("🔄 Phase 0.6: Premiere swap reconciliation (#102)")
        try:
            reconcile_premiere_swaps()
        except Exception as e:
            cleanup_logger.error(f"❌ Error in premiere swap reconciliation: {str(e)}")
        # ==================== END PHASE 0.6 ====================

        total_processed = 0

        # PRIORITY 1: DORMANT (oldest, most aggressive)
        cleanup_logger.info("🔴 Phase 1: Dormant cleanup (delete ALL episodes from abandoned series)")
        dormant_count = run_dormant_cleanup(series_lookup=series_lookup)
        total_processed += dormant_count
        cleanup_logger.info(f"🔴 Dormant result: {dormant_count} operations")
        
        # Check if storage target met after dormant
        if storage_gated and dormant_count > 0:
            current_disk = get_sonarr_disk_space()
            if current_disk and current_disk['free_space_gb'] >= storage_min_gb:
                cleanup_logger.info(f"🎯 TARGET REACHED after dormant: {current_disk['free_space_gb']:.1f}GB >= {storage_min_gb}GB")
                cleanup_logger.info("✅ Stopping cleanup - goal achieved")
                return total_processed
        
        # PRIORITY 2: GRACE WATCHED (delete watched episodes from inactive series)
        cleanup_logger.info("🟡 Phase 2: Grace watched cleanup (delete watched episodes from inactive series)")
        watched_count = run_grace_watched_cleanup(series_lookup=series_lookup)
        total_processed += watched_count
        cleanup_logger.info(f"🟡 Grace watched result: {watched_count} operations")
        
        # Check if storage target met after grace watched
        if storage_gated and watched_count > 0:
            current_disk = get_sonarr_disk_space()
            if current_disk and current_disk['free_space_gb'] >= storage_min_gb:
                cleanup_logger.info(f"🎯 TARGET REACHED after grace watched: {current_disk['free_space_gb']:.1f}GB >= {storage_min_gb}GB")
                cleanup_logger.info("✅ Stopping cleanup - goal achieved")
                return total_processed
        
        # PRIORITY 3: GRACE UNWATCHED (delete unwatched episodes past deadline)
        cleanup_logger.info("⏰ Phase 3: Grace unwatched cleanup (delete unwatched episodes past deadline)")
        unwatched_count = run_grace_unwatched_cleanup(series_lookup=series_lookup)
        total_processed += unwatched_count
        cleanup_logger.info(f"⏰ Grace unwatched result: {unwatched_count} operations")

        # PRIORITY 3.5: CATALOG (tracking_mode='catalog' rules - episeerr#120)
        cleanup_logger.info("📺 Phase 3.5: Catalog cleanup (non-sequential watched tracking)")
        catalog_count = run_catalog_cleanup(series_lookup=series_lookup)
        total_processed += catalog_count
        cleanup_logger.info(f"📺 Catalog result: {catalog_count} operations")

        # PRIORITY 4: MOVIE CLEANUP
        cleanup_logger.info("🎬 Phase 4: Movie cleanup (Radarr movie rules)")
        try:
            from movie_processor import run_movie_cleanup
            movie_count = run_movie_cleanup()
        except Exception as e:
            cleanup_logger.error(f"❌ Error in movie cleanup: {str(e)}")
            movie_count = 0
        total_processed += movie_count
        cleanup_logger.info(f"🎬 Movie cleanup result: {movie_count} operations")

        # Final status
        final_disk = get_sonarr_disk_space()
        cleanup_logger.info("=" * 80)
        cleanup_logger.info("✅ UNIFIED CLEANUP COMPLETED")
        cleanup_logger.info(f"📊 Total operations: {total_processed}")
        cleanup_logger.info(f"   🔴 Dormant: {dormant_count}")
        cleanup_logger.info(f"   🟡 Grace watched: {watched_count}")
        cleanup_logger.info(f"   ⏰ Grace unwatched: {unwatched_count}")
        cleanup_logger.info(f"   📺 Catalog: {catalog_count}")
        cleanup_logger.info(f"   🎬 Movie: {movie_count}")
        
        if final_disk:
            cleanup_logger.info(f"💾 Final free space: {final_disk['free_space_gb']:.1f}GB")
            if storage_gated:
                gate_status = "CLOSED" if final_disk['free_space_gb'] >= storage_min_gb else "STILL OPEN"
                cleanup_logger.info(f"🚪 Storage gate: {gate_status}")
        
        cleanup_logger.info("=" * 80)
        return total_processed
        
    except Exception as e:
        cleanup_logger.error(f"❌ Error in unified cleanup: {str(e)}")
        return 0
# Add these to media_processor.py





def should_trigger_processing(current_progress, trigger_percentage):
    """Check if we've crossed the trigger threshold."""
    return current_progress >= trigger_percentage


def process_webhook_file(webhook_file):
    """
    Process one webhook-triggered watch event from its temp JSON file.
    Caller has already confirmed this is a fresh webhook payload, not a
    cleanup run - this function owns only the matching + processing part.

    Pulled out of main() so an integration that's already running in-process
    (e.g. Jellyfin's polling thread, episeerr#119) can call this directly
    instead of going through main()'s subprocess/argv entry point. main()
    still calls this the same way for every other integration (Tautulli,
    Emby, Plex, the legacy /webhook route) - behavior is unchanged for them.

    Returns True if processing ran, False otherwise (automation held, series
    not found in Sonarr, etc.) - False is never silent: every path logs why.
    """
    if load_global_settings().get('automation_held', False):
        logger.info("⏸️ Automation held - skipping webhook processing")
        return False

    series_name, season_number, episode_number, thetvdb_id, themoviedb_id, prefetch_only = get_server_activity(webhook_file)
    if not series_name:
        logger.warning(f"No webhook data found in {webhook_file} - nothing to process")
        return False

    series_id = get_series_id(series_name, thetvdb_id, themoviedb_id)
    if not series_id:
        logger.warning(f"Series '{series_name}' not found in Sonarr - nothing processed (episeerr#119)")
        return False

    config = load_config()
    config_rule, modified = reconcile_series_drift(series_id, config)
    if modified:
        save_config(config)

    if config_rule:
        rule = config['rules'][config_rule]
        process_episodes_for_webhook(series_id, season_number, episode_number, rule, series_name,
                                     prefetch_only=prefetch_only)
    else:
        update_activity_date(series_id, season_number, episode_number)
    return True


def main():
    """Main entry point - FIXED webhook vs cleanup logic"""
    # Single choke point for every webhook AND every cleanup run (scheduled,
    # manual, movie) - held automation means nothing downloads, unmonitors,
    # or deletes anything, without needing a separate check in each caller.
    if load_global_settings().get('automation_held', False):
        logger.info("⏸️ Automation held - skipping webhook/cleanup processing")
        return False

    # Webhook payload path: each integration (Jellyfin/Emby/Tautulli/Plex) now
    # writes its own per-event temp file and passes it as argv[1], so
    # concurrent events can't clobber each other's file. Cleanup/manual runs
    # (webhooks.py's legacy /webhook route, scheduled cleanup) call this with
    # no argv and fall back to the fixed legacy path.
    webhook_file = sys.argv[1] if len(sys.argv) > 1 else '/app/temp/data_from_server.json'

    # Check if this is a webhook call (has recent webhook data)
    series_name, _, _, _, _, _ = get_server_activity(webhook_file)

    try:
        # Check if webhook file is recent (within last few minutes)
        if os.path.exists(webhook_file):
            file_age = time.time() - os.path.getmtime(webhook_file)
            is_recent_webhook = file_age < 300  # 5 minutes
        else:
            is_recent_webhook = False
    except:
        is_recent_webhook = False

    if series_name and is_recent_webhook:
        # Webhook mode - process the episode that was just watched
        # (or just started, when the integration flagged it prefetch-only)
        return process_webhook_file(webhook_file)
    else:
        # Cleanup mode - run unified cleanup (manual or scheduled)
        run_unified_cleanup()
        return False

if __name__ == "__main__":
    main()