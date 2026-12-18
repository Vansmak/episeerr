"""
Settings Database - Store service configurations
Replaces env vars with database storage for easier management
"""

import sqlite3
import json
import os
from datetime import datetime
from typing import Optional, Dict, Any, List

DB_PATH = os.getenv('SETTINGS_DB_PATH', '/app/data/settings.db')

def init_settings_db():
    """Initialize settings database with all tables"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # Services table - stores connection info for all external services
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_type TEXT NOT NULL,  -- 'sonarr', 'jellyfin', 'emby', 'plex', etc.
            name TEXT NOT NULL,          -- User-friendly name
            enabled BOOLEAN DEFAULT 1,
            url TEXT NOT NULL,
            api_key TEXT,
            config JSON,                 -- Service-specific config
            last_test TIMESTAMP,
            last_test_status TEXT,       -- 'success', 'failed', 'never_tested'
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(service_type, name)
        )
    ''')
    
    # Settings table - general app settings
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            category TEXT,               -- 'general', 'automation', 'ui', etc.
            description TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Quick links table - bookmarks to other services
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS quick_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            icon TEXT,                   -- Icon name or emoji
            order_index INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Quick links table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS quick_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            icon TEXT DEFAULT 'fas fa-link',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Migration: Add open_in_iframe column if it doesn't exist
    try:
        cursor.execute('SELECT open_in_iframe FROM quick_links LIMIT 1')
    except sqlite3.OperationalError:
        try:
            cursor.execute('ALTER TABLE quick_links ADD COLUMN open_in_iframe BOOLEAN DEFAULT 0')
        except sqlite3.OperationalError:
            pass  # Another worker already added it

    # Migration: Add alternate_url column if it doesn't exist
    try:
        cursor.execute('SELECT alternate_url FROM quick_links LIMIT 1')
    except sqlite3.OperationalError:
        try:
            cursor.execute('ALTER TABLE quick_links ADD COLUMN alternate_url TEXT')
        except sqlite3.OperationalError:
            pass  # Another worker already added it

    # Migration: Add custom column if it doesn't exist
    try:
        cursor.execute('SELECT custom FROM quick_links LIMIT 1')
    except sqlite3.OperationalError:
        try:
            cursor.execute('ALTER TABLE quick_links ADD COLUMN custom BOOLEAN DEFAULT 0')
        except sqlite3.OperationalError:
            pass  # Another worker already added it

    # Pending requests table - selection requests waiting for user action
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pending_requests (
            id TEXT PRIMARY KEY,
            series_id INTEGER,
            title TEXT,
            tmdb_id TEXT,
            tvdb_id TEXT,
            data JSON NOT NULL,
            created_at INTEGER NOT NULL
        )
    ''')

    # Feeds table - user-built ICS/RSS feeds, each with a private token link
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS feeds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            event_types JSON NOT NULL,
            scope_mode TEXT NOT NULL DEFAULT 'active_recent',
            scope_rule_names JSON,
            recency_days INTEGER DEFAULT 30,
            lookahead_days INTEGER DEFAULT 14,
            leaving_soon_days INTEGER DEFAULT 3,
            created_at INTEGER NOT NULL,
            last_accessed_at INTEGER
        )
    ''')

    conn.commit()
    conn.close()


def migrate_pending_requests_from_files(requests_dir: str) -> int:
    """
    One-time migration: import any needs_season_selection JSON files from
    requests_dir into the DB, then delete them.  Safe to call on every
    startup — files that are already gone are simply skipped.
    Returns the number of records migrated.
    """
    if not os.path.isdir(requests_dir):
        return 0
    migrated = 0
    for filename in os.listdir(requests_dir):
        if not filename.endswith('.json'):
            continue
        filepath = os.path.join(requests_dir, filename)
        try:
            with open(filepath, 'r') as f:
                data = json.load(f)
            if not data.get('needs_season_selection'):
                continue  # skip Jellyseerr coordination files
            request_id = data.get('id') or filename[:-5]
            add_pending_request(data, request_id=request_id)
            os.remove(filepath)
            migrated += 1
        except Exception:
            pass  # leave the file alone if anything goes wrong
    return migrated


def add_pending_request(data: Dict[str, Any], request_id: str = None) -> str:
    """Insert a pending request. Returns the request id."""
    rid = request_id or data.get('id') or data.get('request_id') or str(data.get('tmdb_id', ''))
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        '''INSERT OR REPLACE INTO pending_requests (id, series_id, title, tmdb_id, tvdb_id, data, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)''',
        (
            rid,
            data.get('series_id'),
            data.get('title'),
            str(data.get('tmdb_id', '') or ''),
            str(data.get('tvdb_id', '') or ''),
            json.dumps(data),
            data.get('created_at') or int(__import__('time').time()),
        )
    )
    conn.commit()
    conn.close()
    return rid


def get_pending_request(request_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a single pending request by id."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('SELECT data FROM pending_requests WHERE id = ?', (request_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        d = json.loads(row['data'])
        d['id'] = request_id
        return d
    return None


def get_all_pending_requests() -> List[Dict[str, Any]]:
    """Return all pending requests ordered newest first."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('SELECT id, data FROM pending_requests ORDER BY created_at DESC')
    rows = cursor.fetchall()
    conn.close()
    results = []
    for row in rows:
        d = json.loads(row['data'])
        d['id'] = row['id']
        results.append(d)
    return results


def find_pending_request_by_series(series_id) -> Optional[Dict[str, Any]]:
    """Find the first pending request for a given Sonarr series_id."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('SELECT id, data FROM pending_requests WHERE series_id = ? LIMIT 1', (int(series_id),))
    row = cursor.fetchone()
    conn.close()
    if row:
        d = json.loads(row['data'])
        d['id'] = row['id']
        return d
    return None


def find_pending_request_by_tmdb(tmdb_id) -> Optional[Dict[str, Any]]:
    """Find the first pending request for a given TMDB id."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('SELECT id, data FROM pending_requests WHERE tmdb_id = ? LIMIT 1', (str(tmdb_id),))
    row = cursor.fetchone()
    conn.close()
    if row:
        d = json.loads(row['data'])
        d['id'] = row['id']
        return d
    return None


def delete_pending_request(request_id: str) -> bool:
    """Delete a pending request. Returns True if a row was deleted."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM pending_requests WHERE id = ?', (request_id,))
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def get_service(service_type: str, name: str = 'default') -> Optional[Dict[str, Any]]:
    """Get a service configuration by type and name"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute(
        'SELECT * FROM services WHERE service_type = ? AND name = ? AND enabled = 1',
        (service_type, name)
    )
    
    row = cursor.fetchone()
    conn.close()
    
    if row:
        service = dict(row)
        if service['config']:
            service['config'] = json.loads(service['config'])
        return service
    return None

def get_all_services() -> List[Dict[str, Any]]:
    """Get all service configurations"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute('SELECT * FROM services ORDER BY service_type, name')
    
    rows = cursor.fetchall()
    conn.close()
    
    services = []
    for row in rows:
        service = dict(row)
        if service['config']:
            service['config'] = json.loads(service['config'])
        services.append(service)
    
    return services

def save_service(service_type: str, name: str, url: str, api_key: str = None, 
                 config: Dict = None, enabled: bool = True) -> int:
    """Save or update a service configuration"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    config_json = json.dumps(config) if config else None
    
    cursor.execute('''
        INSERT INTO services (service_type, name, url, api_key, config, enabled, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(service_type, name) 
        DO UPDATE SET 
            url = excluded.url,
            api_key = excluded.api_key,
            config = excluded.config,
            enabled = excluded.enabled,
            updated_at = CURRENT_TIMESTAMP
    ''', (service_type, name, url, api_key, config_json, enabled))
    
    service_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    return service_id

def update_service_test_result(service_type: str, name: str, status: str):
    """Update the last test result for a service"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute('''
        UPDATE services 
        SET last_test = CURRENT_TIMESTAMP, last_test_status = ?
        WHERE service_type = ? AND name = ?
    ''', (status, service_type, name))
    
    conn.commit()
    conn.close()

def delete_service(service_type: str, name: str):
    """Delete a service configuration"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute('DELETE FROM services WHERE service_type = ? AND name = ?', 
                   (service_type, name))
    
    conn.commit()
    conn.close()

def get_setting(key: str, default: Any = None) -> Any:
    """Get a setting value"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute('SELECT value FROM settings WHERE key = ?', (key,))
    row = cursor.fetchone()
    conn.close()
    
    if row:
        # Try to parse as JSON for complex types
        try:
            return json.loads(row[0])
        except:
            return row[0]
    return default

def set_setting(key: str, value: Any, category: str = 'general', description: str = None):
    """Set a setting value"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # Convert to JSON if not a string
    if not isinstance(value, str):
        value = json.dumps(value)
    
    cursor.execute('''
        INSERT INTO settings (key, value, category, description, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key)
        DO UPDATE SET 
            value = excluded.value,
            category = excluded.category,
            description = COALESCE(excluded.description, description),
            updated_at = CURRENT_TIMESTAMP
    ''', (key, value, category, description))
    
    conn.commit()
    conn.close()

def is_service_disabled(service_type: str, name: str = 'default') -> bool:
    """True if a services row exists for this service and is explicitly disabled.

    Distinct from "no row at all" (never configured), which should still
    fall back to env vars below. This means the operator turned it off via
    the Setup page toggle, and env vars should NOT override that.
    """
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        'SELECT enabled FROM services WHERE service_type = ? AND name = ?',
        (service_type, name)
    )
    row = cursor.fetchone()
    conn.close()
    return row is not None and not row[0]


# Configuration getters with env fallback
def get_sonarr_config() -> Dict[str, str]:
    """Get Sonarr config from DB or env"""
    service = get_service('sonarr', 'default')
    if service:
        cfg = service.get('config') or {}
        return {
            'url': service['url'],
            'api_key': service['api_key'],
            'default_quality_profile_id': cfg.get('default_quality_profile_id'),
        }
    if is_service_disabled('sonarr'):
        return {'url': None, 'api_key': None, 'default_quality_profile_id': None}
    return {
        'url': os.getenv('SONARR_URL'),
        'api_key': os.getenv('SONARR_API_KEY'),
        'default_quality_profile_id': os.getenv('SONARR_QUALITY_PROFILE_ID'),
    }


def get_preferred_quality_profile(service_type: str, profiles: list) -> int:
    """Return the preferred quality profile ID from service config.

    Reads default_quality_profile_id from the service's DB config.  Falls back
    to the first profile in the list if none is set or the stored ID is no
    longer valid, logging a warning so the operator knows to configure it.
    """
    import logging as _lg
    _log = _lg.getLogger(__name__)
    if not profiles:
        return 1
    pref_id = None
    try:
        svc = get_service(service_type, 'default')
        pref_raw = ((svc.get('config') or {}).get('default_quality_profile_id')) if svc else None
        if pref_raw:
            pref_id = int(pref_raw)
    except Exception:
        pass
    if pref_id and any(p['id'] == pref_id for p in profiles):
        return pref_id
    _log.warning(
        f"[{service_type}] %s; using first available: %s (id=%s)",
        "preferred quality profile not found in current list" if pref_id
        else "no preferred quality profile configured",
        profiles[0].get('name', '?'), profiles[0]['id']
    )
    return profiles[0]['id']

def get_radarr_config() -> Optional[Dict[str, Any]]:
    """Get Radarr config from DB or env"""
    service = get_service('radarr', 'default')
    if service:
        cfg = service.get('config') or {}
        return {
            'url': service['url'],
            'api_key': service['api_key'],
            'default_root_folder': cfg.get('default_root_folder'),
            'default_quality_profile_id': cfg.get('default_quality_profile_id'),
        }
    if is_service_disabled('radarr'):
        return None
    if os.getenv('RADARR_URL'):
        return {
            'url': os.getenv('RADARR_URL'),
            'api_key': os.getenv('RADARR_API_KEY'),
            'default_root_folder': os.getenv('RADARR_ROOT_FOLDER'),
            'default_quality_profile_id': os.getenv('RADARR_QUALITY_PROFILE_ID'),
        }
    return None

def get_jellyfin_config() -> Optional[Dict[str, Any]]:
    """Get Jellyfin config from DB or env"""
    service = get_service('jellyfin', 'default')
    if service and service.get('config'):
        config = service['config']
        method = config.get('method', 'polling')  # Changed default from 'progress' to 'polling'
        
        # Base config
        base = {
            'url': service['url'],
            'api_key': service['api_key'],
            'user_id': config.get('user_id'),
            'method': method
        }
        
        # Add method-specific fields
        if method == 'polling':
            trigger_percent = config.get('trigger_percentage', config.get('trigger_percent', 50.0))
            base.update({
                'poll_interval': config.get('poll_interval', 900),
                'trigger_percentage': trigger_percent
            })
        else:  # progress mode
            base.update({
                'trigger_min': config.get('trigger_min', 50.0),
                'trigger_max': config.get('trigger_max', 55.0)
            })
        
        return base

    if is_service_disabled('jellyfin'):
        return None

    # Fallback to env
    if os.getenv('JELLYFIN_URL'):
        method = 'progress' if os.getenv('JELLYFIN_TRIGGER_MIN') else 'polling'
        base_config = {
            'url': os.getenv('JELLYFIN_URL'),
            'api_key': os.getenv('JELLYFIN_API_KEY'),
            'user_id': os.getenv('JELLYFIN_USER_ID'),
            'method': method
        }
        
        if method == 'polling':
            base_config.update({
                'poll_interval': int(os.getenv('JELLYFIN_POLL_INTERVAL', '900')),
                'trigger_percentage': float(os.getenv('JELLYFIN_TRIGGER_PERCENTAGE', os.getenv('JELLYFIN_TRIGGER_PERCENT', '50.0')))
            })
        else:
            base_config.update({
                'trigger_min': float(os.getenv('JELLYFIN_TRIGGER_MIN', '50.0')),
                'trigger_max': float(os.getenv('JELLYFIN_TRIGGER_MAX', '55.0'))
            })
        
        return base_config
    return None

def get_plex_config() -> Optional[Dict[str, Any]]:
    """Get Plex config from DB or env"""
    service = get_service('plex', 'default')
    if service and service.get('config'):
        cfg = service['config']
        return {
            'url':                service['url'],
            'api_key':            service['api_key'],
            'detection_method':   cfg.get('detection_method', 'scrobble'),
            'progress_threshold': float(cfg.get('progress_threshold', 50.0)),
            'polling_interval':   int(cfg.get('polling_interval', 15)),
        }
    if is_service_disabled('plex'):
        return None
    # Fallback to env
    if os.getenv('PLEX_URL'):
        return {
            'url':                os.getenv('PLEX_URL'),
            'api_key':            os.getenv('PLEX_TOKEN') or os.getenv('PLEX_API_KEY'),
            'detection_method':   os.getenv('PLEX_DETECTION_METHOD', 'scrobble'),
            'progress_threshold': float(os.getenv('PLEX_PROGRESS_THRESHOLD', '50.0')),
            'polling_interval':   int(os.getenv('PLEX_POLLING_INTERVAL', '15')),
        }
    return None


def get_tautulli_config() -> Optional[Dict[str, Any]]:
    """Get Tautulli config from DB or env"""
    service = get_service('tautulli', 'default')
    if service:
        cfg = service.get('config') or {}
        return {
            'url':           service['url'],
            'api_key':       service['api_key'],
            'override_plex': bool(cfg.get('override_plex', False)),
        }
    if is_service_disabled('tautulli'):
        return None
    # Fallback to env
    if os.getenv('TAUTULLI_URL'):
        return {
            'url':           os.getenv('TAUTULLI_URL'),
            'api_key':       os.getenv('TAUTULLI_API_KEY'),
            'override_plex': False,
        }
    return None


def get_emby_config() -> Optional[Dict[str, Any]]:
    """Get Emby config from DB or env"""
    service = get_service('emby', 'default')
    if service and service.get('config'):
        return {
            'url': service['url'],
            'api_key': service['api_key'],
            'user_id': service['config'].get('user_id'),
            'poll_interval': service['config'].get('poll_interval', 900),
            'trigger_percentage': service['config'].get('trigger_percentage', 50.0)
        }

    if is_service_disabled('emby'):
        return None

    # Fallback to env
    if os.getenv('EMBY_URL'):
        return {
            'url': os.getenv('EMBY_URL'),
            'api_key': os.getenv('EMBY_API_KEY'),
            'user_id': os.getenv('EMBY_USER_ID'),
            'poll_interval': int(os.getenv('EMBY_POLL_INTERVAL', '900')),
            'trigger_percentage': float(os.getenv('EMBY_TRIGGER_PERCENTAGE', '50.0'))
        }
    return None

# Quick Links Functions
def get_all_quick_links():
    """Get all quick links"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute('''
        SELECT id, name, url, icon, open_in_iframe, alternate_url, custom, created_at
        FROM quick_links
        ORDER BY created_at ASC
    ''')

    links = []
    for row in cursor.fetchall():
        keys = row.keys()
        links.append({
            'id': row['id'],
            'name': row['name'],
            'url': row['url'],
            'icon': row['icon'],
            'open_in_iframe': bool(row['open_in_iframe']) if 'open_in_iframe' in keys else False,
            'alternate_url': row['alternate_url'] if 'alternate_url' in keys else None,
            'custom': bool(row['custom']) if 'custom' in keys else False,
            'created_at': row['created_at']
        })

    conn.close()
    return links

def add_quick_link(name, url, icon='fas fa-link', open_in_iframe=False, alternate_url=None, custom=False):
    """Add a new quick link"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    cursor.execute('''
        INSERT INTO quick_links (name, url, icon, open_in_iframe, alternate_url, custom)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (name, url, icon, 1 if open_in_iframe else 0, alternate_url or None, 1 if custom else 0))

    link_id = cursor.lastrowid
    conn.commit()
    conn.close()

    return link_id

def delete_quick_link(link_id):
    """Delete a quick link"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute('DELETE FROM quick_links WHERE id = ?', (link_id,))
    
    conn.commit()
    conn.close()
    
    return True

def get_quick_link_by_id(link_id):
    """Get a single quick link by ID"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute('SELECT * FROM quick_links WHERE id = ?', (link_id,))
    row = cursor.fetchone()
    conn.close()
    
    if row:
        return dict(row)
    return None



# Feeds Functions
def save_feed(name, event_types, scope_mode='active_recent', scope_rule_names=None,
              recency_days=30, lookahead_days=14, leaving_soon_days=3, token=None):
    """Create a new feed. Returns the generated token."""
    import secrets
    token = token or secrets.token_urlsafe(24)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO feeds (token, name, event_types, scope_mode, scope_rule_names,
                           recency_days, lookahead_days, leaving_soon_days, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        token, name, json.dumps(event_types), scope_mode,
        json.dumps(scope_rule_names) if scope_rule_names else None,
        recency_days, lookahead_days, leaving_soon_days, int(datetime.now().timestamp())
    ))
    conn.commit()
    conn.close()
    return token


def update_feed(feed_id, name, event_types, scope_mode, scope_rule_names=None,
                 recency_days=30, lookahead_days=14, leaving_soon_days=3):
    """Update an existing feed's settings (token never changes)."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE feeds
        SET name = ?, event_types = ?, scope_mode = ?, scope_rule_names = ?,
            recency_days = ?, lookahead_days = ?, leaving_soon_days = ?
        WHERE id = ?
    ''', (
        name, json.dumps(event_types), scope_mode,
        json.dumps(scope_rule_names) if scope_rule_names else None,
        recency_days, lookahead_days, leaving_soon_days, feed_id
    ))
    conn.commit()
    conn.close()


def _feed_row_to_dict(row):
    d = dict(row)
    d['event_types'] = json.loads(d['event_types']) if d.get('event_types') else []
    d['scope_rule_names'] = json.loads(d['scope_rule_names']) if d.get('scope_rule_names') else []
    return d


def list_feeds():
    """Return all feeds, newest first."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM feeds ORDER BY created_at DESC')
    rows = cursor.fetchall()
    conn.close()
    return [_feed_row_to_dict(row) for row in rows]


def get_feed_by_token(token):
    """Fetch a single feed by its public token."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM feeds WHERE token = ?', (token,))
    row = cursor.fetchone()
    conn.close()
    return _feed_row_to_dict(row) if row else None


def get_feed_by_id(feed_id):
    """Fetch a single feed by its id."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM feeds WHERE id = ?', (feed_id,))
    row = cursor.fetchone()
    conn.close()
    return _feed_row_to_dict(row) if row else None


def delete_feed(feed_id):
    """Delete a feed."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM feeds WHERE id = ?', (feed_id,))
    conn.commit()
    conn.close()
    return True


def touch_feed_accessed(token):
    """Record that a feed's public link was just fetched."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('UPDATE feeds SET last_accessed_at = ? WHERE token = ?',
                   (int(datetime.now().timestamp()), token))
    conn.commit()
    conn.close()


# Initialize database on import
init_settings_db()