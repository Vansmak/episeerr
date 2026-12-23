# modified_episeerr.py
import os
import json
import time
from datetime import datetime, timezone
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import logging
import threading
import re
from logging.handlers import RotatingFileHandler
from dotenv import load_dotenv
from logging_config import main_logger as logger
# Load environment variables
load_dotenv()

# ── Shared HTTP session with retry/backoff ────────────────────────────────────
# Retries on connection errors and 5xx responses (backoff: 1s, 2s, 4s).
# POST/DELETE are only retried on connection-level failures (not on bad status
# codes) to avoid double-writes; GET/PUT retry on status codes too.
#
# connect=1 caps connection-level retries (unreachable host, refused, DNS
# failure) independently of total: a host that's actually unreachable won't
# start responding on attempt 3 just because it didn't on attempt 1, so
# retrying it 3x like a transient 5xx just stacks timeouts - measured 46s
# worst case (4 attempts x 10s + backoff) with connect uncapped, which blows
# past gunicorn's 30s worker timeout and gets the worker SIGKILLed instead of
# ever raising a catchable exception. connect=1 bounds that to ~21s.
_retry = Retry(
    total=3,
    connect=1,
    backoff_factor=1,          # sleeps: 1s, 2s, 4s
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET", "PUT"],   # status-code retries only for idempotent methods
    raise_on_status=False,
)

# Many call sites across the codebase (get_sonarr_series, etc.) don't pass an
# explicit timeout=. Without one, a *arr host that's unreachable at the network
# level (not just refusing connections) hangs on the OS TCP connect timeout
# (100s+) instead of failing fast - long enough for gunicorn's 30s worker
# timeout to SIGKILL the worker mid-request rather than the call ever raising
# a catchable exception. Default every request through this session to 10s
# (matching the timeout the explicit call sites already use) unless the caller
# overrides it.
class TimeoutHTTPAdapter(HTTPAdapter):
    DEFAULT_TIMEOUT = 10

    def send(self, request, **kwargs):
        if kwargs.get('timeout') is None:
            kwargs['timeout'] = self.DEFAULT_TIMEOUT
        return super().send(request, **kwargs)

http = requests.Session()
http.mount("http://",  TimeoutHTTPAdapter(max_retries=_retry))
http.mount("https://", TimeoutHTTPAdapter(max_retries=_retry))
# ─────────────────────────────────────────────────────────────────────────────

# ── Shared SSRF-safe media-art proxy ──────────────────────────────────────────
# Several integrations (Emby, Jellyfin, Plex) each had their own /art?url=...
# route proxying an arbitrary server-supplied URL back to the browser, to dodge
# mixed-content/CORS issues loading posters from a LAN media server. Copy-
# pasted across files, so a real SSRF + reflected-content-type report against
# Sonos's version (fixed separately in integrations/sonos.py, which needs its
# own multi-host zone-discovery allowlist) meant the same unguarded pattern was
# sitting in three more places with zero protection at all - not even a weak
# denylist. Centralized here so there's exactly one place this logic lives.
def host_resolves_to_private_or_reserved(hostname: str) -> bool:
    """True if hostname resolves to a private/loopback/link-local/reserved
    address, or can't be resolved at all (fail closed)."""
    import socket
    import ipaddress
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return True
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return True
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


def media_art_proxy(raw_url: str, allowed_hosts, *, headers: dict = None, timeout: int = 8):
    """
    SSRF-safe fetch-and-return for a media-server art proxy route.

    A private/loopback/link-local/reserved target is only fetched if its
    hostname is in allowed_hosts (the integration's own configured server(s));
    a genuinely public host (CDN art, a remote media server) is allowed
    through unchanged. Redirects are followed manually, re-validating each
    hop, instead of trusting requests' default follow-anywhere behavior.
    The response is rejected unless Content-Type starts with image/, closing
    off the reflected-content-type-as-same-origin-HTML angle.

    `headers` (e.g. Jellyfin's API key) is only ever attached when the
    request is actually going to a host in allowed_hosts - otherwise any
    caller could point `raw_url` at a host of their choosing and have this
    function hand it the configured media server's own credentials.
    Re-checked on every redirect hop for the same reason.

    Returns a ready-to-use Flask Response.
    """
    from flask import Response
    from urllib.parse import unquote, urlparse

    raw_url = (raw_url or '').strip()
    if not raw_url:
        return Response('Missing url parameter', status=400)
    url = unquote(raw_url)

    for _ in range(5):
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return Response('Forbidden', status=403)
        if host_resolves_to_private_or_reserved(parsed.hostname) and parsed.hostname not in allowed_hosts:
            return Response('Forbidden', status=403)
        request_headers = headers if (headers and parsed.hostname in allowed_hosts) else {}
        try:
            r = http.get(url, timeout=timeout, stream=True, allow_redirects=False,
                         headers=request_headers)
        except Exception as e:
            logger.debug(f"Art proxy failed for {url}: {e}")
            return Response('Not found', status=404)
        if r.is_redirect:
            location = r.headers.get('Location', '')
            if not location:
                return Response('Not found', status=404)
            url = requests.compat.urljoin(url, location)
            continue
        break
    else:
        return Response('Too many redirects', status=403)

    if r.status_code != 200:
        return Response('Not found', status=404)

    content_type = r.headers.get('Content-Type', 'image/jpeg')
    if not content_type.lower().startswith('image/'):
        return Response('Forbidden', status=403)

    resp = Response(r.content, status=200, content_type=content_type)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp
# ─────────────────────────────────────────────────────────────────────────────

# ============================================================
# DATABASE SUPPORT - Get settings from DB first, fallback to .env
# ============================================================
from settings_db import get_sonarr_config, get_service

def normalize_url(url):
    """Remove leading/trailing whitespaces and trailing / from URLs"""
    if url is None:
        return None
    normalized_url = url.strip().rstrip('/')
    return normalized_url

def get_sonarr_settings():
    config = get_sonarr_config()
    if config:
        return normalize_url(config.get('url')), config.get('api_key')
    # Fallback to env
    return normalize_url(os.getenv('SONARR_URL')), os.getenv('SONARR_API_KEY')

def get_jellyfin_settings():
    config = get_service('jellyfin', 'default')
    if config:
        return (normalize_url(config.get('url')), 
                config.get('api_key'),
                config.get('config', {}).get('user_id'))
    # Fallback to env
    return (normalize_url(os.getenv('JELLYFIN_URL')),
            os.getenv('JELLYFIN_API_KEY'),
            os.getenv('JELLYFIN_USER_ID'))

def get_tautulli_settings():
    config = get_service('tautulli', 'default')
    if config:
        return normalize_url(config.get('url')), config.get('api_key')
    # Fallback to env
    return normalize_url(os.getenv('TAUTULLI_URL')), os.getenv('TAUTULLI_API_KEY')

def get_emby_settings():
    config = get_service('emby', 'default')
    if config:
        return (normalize_url(config.get('url')), 
                config.get('api_key'),
                config.get('config', {}).get('user_id'))
    # Fallback to env
    return (normalize_url(os.getenv('EMBY_URL')),
            os.getenv('EMBY_API_KEY'),
            os.getenv('EMBY_USER_ID'))

def media_server_auth_headers(api_key):
    """Auth headers for Jellyfin/Emby API requests.

    Sends both the legacy X-Emby-Token header (Emby, and older Jellyfin
    with EnableLegacyAuthorization still on) and the Authorization header
    Jellyfin 12+ requires by default - it stopped accepting X-Emby-Token
    (and ?api_key=) entirely unless legacy auth is explicitly re-enabled.
    Sending both is harmless: each server just uses whichever it understands.
    """
    return {
        'X-Emby-Token': api_key,
        'Authorization': f'MediaBrowser Token="{api_key}"'
    }

# In modified_episeerr.py
REQUESTS_DIR = os.path.join(os.getcwd(), 'requests')



# Sonarr connection details - DB first, fallback to .env
SONARR_URL, SONARR_API_KEY = get_sonarr_settings()

# episeerr_utils.py
EPISEERR_DEFAULT_TAG_ID = None
EPISEERR_SELECT_TAG_ID = None

# Directory to store pending requests
REQUESTS_DIR = os.path.join(os.getcwd(), 'data', 'requests')
os.makedirs(REQUESTS_DIR, exist_ok=True)
# Store pending episode selections
# Format: {series_id: {'title': 'Series Title', 'season': 1, 'episodes': [1, 2, 3, ...]}}
pending_selections = {}
# Optional tag creation - defaults to False for safety
AUTO_CREATE_TAGS = os.getenv('EPISEERR_AUTO_CREATE_TAGS', 'false').lower() == 'true'

# Log the setting at startup
if AUTO_CREATE_TAGS:
    logger.info("Auto-create tags ENABLED - will create episeerr_default and episeerr_select tags")
else:
    logger.info("Auto-create tags DISABLED - please create tags manually if using tag-based workflows")



def get_sonarr_headers():
    """Get headers for Sonarr API requests."""
    return {
        'X-Api-Key': SONARR_API_KEY,
        'Content-Type': 'application/json'
    }

_tags_cache = None
_tags_cache_time = 0
_TAGS_CACHE_TTL = 60  # seconds

def get_sonarr_tags():
    """Fetch all Sonarr tags with a 60s in-memory cache."""
    global _tags_cache, _tags_cache_time
    now = time.time()
    if _tags_cache is not None and (now - _tags_cache_time) < _TAGS_CACHE_TTL:
        return _tags_cache
    try:
        headers = get_sonarr_headers()
        resp = http.get(f"{SONARR_URL}/api/v3/tag", headers=headers, timeout=10)
        if resp.ok:
            _tags_cache = resp.json()
            _tags_cache_time = now
            return _tags_cache
    except Exception as e:
        logger.warning(f"Could not fetch Sonarr tags: {e}")
    return _tags_cache or []

def invalidate_tags_cache():
    global _tags_cache, _tags_cache_time
    _tags_cache = None
    _tags_cache_time = 0

def create_episeerr_default_tag():
    """Create a single 'episeerr_default' tag in Sonarr and return its ID."""
    global EPISEERR_DEFAULT_TAG_ID
    
    if not AUTO_CREATE_TAGS:
        logger.debug("Tag auto-creation disabled, checking for existing episeerr_default tag")
        # Still check if tag exists, just don't create it
        try:
            for tag in get_sonarr_tags():
                if tag['label'].lower() in ('episeerr_default', 'episeerr-default'):
                    EPISEERR_DEFAULT_TAG_ID = tag['id']
                    logger.info(f"Found existing '{tag['label']}' tag with ID {EPISEERR_DEFAULT_TAG_ID}")
                    return EPISEERR_DEFAULT_TAG_ID

            logger.warning("episeerr_default tag not found. Please create manually in Sonarr or set EPISEERR_AUTO_CREATE_TAGS=true")
            return None

        except Exception as e:
            logger.warning(f"Could not check for existing tags: {str(e)}")
            return None

    # Original auto-creation logic (when AUTO_CREATE_TAGS=true)
    if EPISEERR_DEFAULT_TAG_ID is not None:
        logger.debug(f"'episeerr_default' tag ID already set: {EPISEERR_DEFAULT_TAG_ID}")
        return EPISEERR_DEFAULT_TAG_ID

    try:
        headers = get_sonarr_headers()
        logger.debug(f"Fetching tags from {SONARR_URL}/api/v3/tag")
        tags = get_sonarr_tags()

        # Accept the legacy underscore label too (episeerr#104) - Sonarr v5
        # rejects creating it, but an already-existing one from before the
        # upgrade (or before migrate_legacy_episeerr_tags() ran) still works.
        for tag in tags:
            if tag['label'].lower() in ('episeerr_default', 'episeerr-default'):
                EPISEERR_DEFAULT_TAG_ID = tag['id']
                logger.info(f"Found existing '{tag['label']}' tag with ID {EPISEERR_DEFAULT_TAG_ID}")
                return EPISEERR_DEFAULT_TAG_ID

        logger.debug("No 'episeerr-default' tag found, creating new tag")
        tag_create_response = http.post(
            f"{SONARR_URL}/api/v3/tag",
            headers=headers,
            json={"label": "episeerr-default"},
            timeout=10
        )
        if tag_create_response.ok:
            EPISEERR_DEFAULT_TAG_ID = tag_create_response.json().get('id')
            logger.info(f"Created tag: 'episeerr_default' with ID {EPISEERR_DEFAULT_TAG_ID}")
            invalidate_tags_cache()
            return EPISEERR_DEFAULT_TAG_ID
        else:
            logger.error(f"Failed to create episeerr_default tag. Status: {tag_create_response.status_code}, Response: {tag_create_response.text}")
            return None
       
    except requests.Timeout:
        logger.error("Request to Sonarr timed out while creating 'episeerr_default' tag")
        return None
    except Exception as e:
        logger.error(f"Error creating 'episeerr_default' tag: {str(e)}")
        return None

def create_episeerr_select_tag():
    """Create a single 'episeerr_select' tag in Sonarr and return its ID."""
    global EPISEERR_SELECT_TAG_ID
    
    if not AUTO_CREATE_TAGS:
        logger.debug("Tag auto-creation disabled, checking for existing episeerr_select tag")
        # Still check if tag exists, just don't create it
        try:
            for tag in get_sonarr_tags():
                if tag['label'].lower() in ('episeerr_select', 'episeerr-select'):
                    EPISEERR_SELECT_TAG_ID = tag['id']
                    logger.info(f"Found existing '{tag['label']}' tag with ID {EPISEERR_SELECT_TAG_ID}")
                    return EPISEERR_SELECT_TAG_ID

            logger.warning("episeerr_select tag not found. Please create manually in Sonarr or set EPISEERR_AUTO_CREATE_TAGS=true")
            return None

        except Exception as e:
            logger.warning(f"Could not check for existing tags: {str(e)}")
            return None

    # Original auto-creation logic (when AUTO_CREATE_TAGS=true)
    if EPISEERR_SELECT_TAG_ID is not None:
        logger.debug(f"'episeerr_select' tag ID already set: {EPISEERR_SELECT_TAG_ID}")
        return EPISEERR_SELECT_TAG_ID

    try:
        headers = get_sonarr_headers()
        logger.debug(f"Fetching tags from {SONARR_URL}/api/v3/tag")
        tags = get_sonarr_tags()

        # Accept the legacy underscore label too (episeerr#104) - see
        # create_episeerr_default_tag() for why.
        for tag in tags:
            if tag['label'].lower() in ('episeerr_select', 'episeerr-select'):
                EPISEERR_SELECT_TAG_ID = tag['id']
                logger.info(f"Found existing '{tag['label']}' tag with ID {EPISEERR_SELECT_TAG_ID}")
                return EPISEERR_SELECT_TAG_ID

        logger.debug("No 'episeerr-select' tag found, creating new tag")
        tag_create_response = http.post(
            f"{SONARR_URL}/api/v3/tag",
            headers=headers,
            json={"label": "episeerr-select"},
            timeout=10
        )
        if tag_create_response.ok:
            EPISEERR_SELECT_TAG_ID = tag_create_response.json().get('id')
            logger.info(f"Created tag: 'episeerr_select' with ID {EPISEERR_SELECT_TAG_ID}")
            invalidate_tags_cache()
            return EPISEERR_SELECT_TAG_ID
        else:
            logger.error(f"Failed to create episeerr_select tag. Status: {tag_create_response.status_code}, Response: {tag_create_response.text}")
            return None
       
    except requests.Timeout:
        logger.error("Request to Sonarr timed out while creating 'episeerr_select' tag")
        return None
    except Exception as e:
        logger.error(f"Error creating 'episeerr_select' tag: {str(e)}")
        return None
def is_episeerr_tag(label):
    """True if this Sonarr tag label is one of ours, under either prefix
    (episeerr#104: 'episeerr_' is the legacy, pre-Sonarr-v5 delimiter;
    'episeerr-' is what's created going forward)."""
    label = (label or '').lower()
    return label.startswith('episeerr_') or label.startswith('episeerr-')


def strip_episeerr_prefix(label):
    """Strip whichever episeerr prefix (legacy '_' or current '-') this tag
    label uses, returning just the rule/control-tag name. '' if neither
    prefix matches."""
    label = (label or '').lower()
    if label.startswith('episeerr_'):
        return label[len('episeerr_'):]
    if label.startswith('episeerr-'):
        return label[len('episeerr-'):]
    return ''


def sanitize_tag_label(rule_name):
    """
    Build a Sonarr-v5-safe tag label for a rule name: episeerr-<rule-name>,
    lowercased, with anything outside [a-z0-9-] (including the legacy '_'
    delimiter and any underscores already in the rule name itself) collapsed
    to a single '-'. Sonarr v5 enforces ^[a-z0-9-]+$ on tag labels and rejects
    the old 'episeerr_<rulename>' form outright (episeerr#104).
    """
    raw = f"episeerr-{rule_name}".lower()
    sanitized = re.sub(r'[^a-z0-9-]+', '-', raw)
    sanitized = re.sub(r'-+', '-', sanitized).strip('-')
    return sanitized


def migrate_legacy_episeerr_tags():
    """
    One-time-per-Sonarr migration (episeerr#104): rename every existing
    'episeerr_*' tag to its Sonarr-v5-safe 'episeerr-*' form in place, via
    Sonarr's tag rename endpoint - the tag ID (and every series association
    on it) is preserved, nothing is re-tagged or re-matched.

    Safe to call on every startup: already-migrated tags (no 'episeerr_'
    tags left) make this a single GET and nothing else. A target label that
    already exists as a *different* tag (unexpected - would mean both an
    old and a new tag for the same rule somehow coexist) is left alone and
    logged rather than merged, since merging would mean reassigning every
    series on the old tag to the new one's ID, which is real enough risk
    to leave as a manual cleanup step rather than something it force-fixes
    silently.

    Harmless on Sonarr v4 too - hyphens are valid there as well, so this
    isn't gated on detecting the Sonarr version.
    """
    try:
        headers = get_sonarr_headers()
        tags = get_sonarr_tags()
        legacy_tags = [t for t in tags if t['label'].lower().startswith('episeerr_')]
        if not legacy_tags:
            return 0

        existing_labels = {t['label'].lower() for t in tags}
        migrated = 0

        for tag in legacy_tags:
            old_label = tag['label']
            rule_or_control_name = old_label.lower()[len('episeerr_'):]
            new_label = sanitize_tag_label(rule_or_control_name) if rule_or_control_name not in (
                'select', 'default'
            ) else f"episeerr-{rule_or_control_name}"

            if new_label == old_label.lower():
                continue  # nothing to change (shouldn't happen, but cheap to check)

            if new_label in existing_labels:
                logger.warning(
                    f"Tag migration: '{old_label}' would rename to '{new_label}', which "
                    f"already exists as a separate tag - leaving both as-is, check Sonarr manually"
                )
                continue

            resp = http.put(
                f"{SONARR_URL}/api/v3/tag/{tag['id']}",
                headers=headers,
                json={"id": tag['id'], "label": new_label},
                timeout=10
            )
            if resp.ok:
                logger.info(f"Tag migration: renamed '{old_label}' -> '{new_label}' (ID {tag['id']} unchanged)")
                existing_labels.discard(old_label.lower())
                existing_labels.add(new_label)
                migrated += 1
            else:
                logger.error(f"Tag migration: failed to rename '{old_label}' -> '{new_label}': {resp.text}")

        if migrated:
            invalidate_tags_cache()
        return migrated

    except Exception as e:
        logger.error(f"Tag migration error: {e}", exc_info=True)
        return 0


def get_or_create_rule_tag_id(rule_name):
    """
    Create episeerr-<rulename> tag in Sonarr if doesn't exist (sanitized to
    Sonarr v5's ^[a-z0-9-]+$ - episeerr#104). Returns tag ID.

    Args:
        rule_name: Name of the rule (e.g., 'one_at_a_time')

    Returns:
        int: Tag ID or None if failed
    """
    try:
        tag_label = sanitize_tag_label(rule_name)
        legacy_label = f"episeerr_{rule_name}".lower()
        headers = get_sonarr_headers()

        # Check if tag already exists under either the new sanitized form or
        # the legacy underscore form (pre-migration / migration hasn't run
        # yet this session) - never create a duplicate for the same rule.
        tags = get_sonarr_tags()

        for tag in tags:
            label_lower = tag['label'].lower()
            if label_lower == tag_label or label_lower == legacy_label:
                logger.debug(f"Found existing tag '{tag['label']}' with ID {tag['id']}")
                return tag['id']

        # Tag doesn't exist - create it
        logger.info(f"Creating new tag '{tag_label}'")
        tag_create_response = http.post(
            f"{SONARR_URL}/api/v3/tag",
            headers=headers,
            json={"label": tag_label},
            timeout=10
        )
        
        if tag_create_response.ok:
            tag_id = tag_create_response.json().get('id')
            logger.info(f"✓ Created tag '{tag_label}' with ID {tag_id}")
            invalidate_tags_cache()
            return tag_id
        else:
            logger.error(f"Failed to create tag '{tag_label}': {tag_create_response.text}")
            return None
            
    except requests.exceptions.ConnectionError:
        logger.warning(f"Error creating rule tag '{rule_name}': Sonarr not reachable")
        return None
    except Exception as e:
        logger.error(f"Error creating rule tag '{rule_name}': {str(e)}")
        return None


def get_tag_mapping():
    """
    Get dict of tag_id → tag_name from Sonarr.
    
    Returns:
        dict: {tag_id: tag_label} or empty dict on failure
    """
    try:
        tags = get_sonarr_tags()
        if tags:
            return {tag['id']: tag['label'] for tag in tags}
        else:
            logger.error("Failed to get tag mapping: empty response")
            return {}
            
    except Exception as e:
        logger.error(f"Error getting tag mapping: {str(e)}")
        return {}


def resolve_rule_from_tags(series_tags, tag_mapping, config):
    """
    Given a series' current Sonarr tags, figure out what Episeerr should do
    with it. Shared by the live SeriesAdd webhook handler and reconcile.py's
    episeerr_delay sweep so the two can never disagree about what a tag
    combination means.

    Args:
        series_tags: list of tag IDs (int) or labels (str, webhook format)
        tag_mapping: {tag_id: tag_label} from get_tag_mapping()
        config: loaded Episeerr config (for rule lookups + default_rule)

    Returns:
        (assigned_rule: str|None, is_select_request: bool)
        - is_select_request=True: episeerr_select present, ignore assigned_rule
        - assigned_rule set: either a direct episeerr_<rulename> match, or
          episeerr_default resolved through config['default_rule'] (dynamic -
          follows whichever rule is currently flagged default, not a rule
          literally named "default")
        - both falsy: no recognized episeerr tag on this series
    """
    reverse_tag_mapping = {label.lower(): tag_id for tag_id, label in tag_mapping.items()}

    for tag_item in series_tags:
        if isinstance(tag_item, int):
            tag_label = tag_mapping.get(tag_item, '').lower()
        elif isinstance(tag_item, str):
            tag_label = tag_item.lower()
            if tag_label not in reverse_tag_mapping:
                logger.warning(f"Tag label '{tag_item}' not found in Sonarr tags")
                continue
        else:
            logger.error(f"Unexpected tag type: {tag_item} (type: {type(tag_item)})")
            continue

        # Accept both the legacy 'episeerr_' prefix and the Sonarr-v5-safe
        # 'episeerr-' prefix (episeerr#104) - existing installs may still have
        # underscore-labeled tags even after migrate_legacy_episeerr_tags()
        # runs, if that migration hasn't reached this Sonarr yet or a tag was
        # recreated manually.
        if tag_label.startswith('episeerr_'):
            rule_name = tag_label[len('episeerr_'):]
        elif tag_label.startswith('episeerr-'):
            rule_name = tag_label[len('episeerr-'):]
        else:
            continue
        if not rule_name:
            continue

        if rule_name == 'select':
            logger.info("Detected episeerr_select tag -> selection workflow")
            return None, True

        if rule_name == 'default':
            default_rule_name = config.get('default_rule', 'default')
            if default_rule_name in config.get('rules', {}):
                logger.info(f"Detected episeerr_default tag -> resolved to current default rule '{default_rule_name}'")
                return default_rule_name, False
            logger.warning(f"episeerr_default tag present but default rule '{default_rule_name}' missing from config")
            return None, False

        # Direct rule tag - case-insensitive, hyphen/underscore-tolerant lookup.
        # A Sonarr-v5-safe tag sanitizes a rule name like 'one_at_a_time' down
        # to 'one-at-a-time', so the comparison has to fold both sides the
        # same way rather than just lowercasing.
        normalized_tag_rule = rule_name.lower().replace('-', '_')
        actual_rule_name = next(
            (rn for rn in config.get('rules', {}).keys()
             if rn.lower().replace('-', '_') == normalized_tag_rule),
            None
        )
        if actual_rule_name:
            logger.info(f"Detected direct rule tag: episeerr-{rule_name} -> matched rule '{actual_rule_name}'")
            return actual_rule_name, False

        logger.warning(f"Ignoring unknown rule tag: episeerr-{rule_name} (available: {list(config.get('rules', {}).keys())})")

    return None, False


def get_episeerr_delay_profile_id():
    """
    Find the custom delay profile that should contain episeerr tags.
    Looks for any profile that already has at least one episeerr_* tag.
    Falls back to first non-default profile if none found.
    """
    try:
        headers = get_sonarr_headers()
        resp = http.get(f"{SONARR_URL}/api/v3/delayprofile", headers=headers, timeout=10)
        
        if not resp.ok:
            logger.error(f"Failed to get delay profiles: {resp.status_code}")
            return None
        
        profiles = resp.json()
        
        # Look for profile with any episeerr tag
        for p in profiles:
            tags = p.get('tags', [])
            if tags:
                # Get tag names
                tag_map = get_tag_mapping()
                tag_names = [tag_map.get(tid, '').lower() for tid in tags]
                if any(is_episeerr_tag(n) for n in tag_names):
                    logger.info(f"Using Episeerr delay profile ID {p['id']}")
                    return p['id']
        
        # No episeerr profile found → use first non-default (highest priority)
        for p in profiles:
            if p.get('order', 0) < 2147483647:  # default has max int order
                logger.info(f"No episeerr profile found - using first custom profile ID {p['id']}")
                return p['id']
        
        logger.warning("No suitable delay profile found")
        return None
        
    except requests.exceptions.ConnectionError:
        logger.warning("Sonarr not reachable - skipping delay profile lookup")
        return None
    except Exception as e:
        logger.error(f"Error finding Episeerr delay profile: {str(e)}")
        return None



# ============================================================================
# NEW TAG SYSTEM: Control tags only in delay profile
# ============================================================================

def update_delay_profile_with_control_tags():
    """
    Update delay profile to ONLY include the transient control tags:
    - episeerr_select
    - episeerr_delay

    episeerr_default is deliberately NOT bound here: for processing purposes
    it behaves just like any other episeerr_<rulename> tag - resolved
    dynamically through config['default_rule'] instead of a literal rule
    named "default" (see resolve_rule_from_tags), then swapped for the real
    resolved rule's tag via sync_rule_tag_to_sonarr, same as any direct rule
    tag. But it's still a rule tag, not a workflow marker: binding it to the
    delay profile would permanently block Sonarr's automatic RSS grabs for
    every series left on the default rule, well past initial processing.
    If you want a series protected against Episeerr being down at the
    moment it's tagged, pair episeerr_default (or any rule tag) with
    episeerr_delay manually - see reconcile.check_delay_tagged_series().

    Rule tags (episeerr_default, episeerr_one_at_a_time, episeerr_get1keepseason,
    etc.) are NOT included, to allow immediate downloads after processing.

    Returns:
        bool: True if successful, False otherwise
    """
    logger.info("=== Updating delay profile with control tags only ===")

    try:
        profile_id = get_episeerr_delay_profile_id()
        if not profile_id:
            logger.warning("No custom delay profile found - skipping sync")
            return False

        headers = get_sonarr_headers()

        # Get current profile
        get_resp = http.get(f"{SONARR_URL}/api/v3/delayprofile/{profile_id}", headers=headers)
        if not get_resp.ok:
            logger.error(f"Failed to get delay profile: {get_resp.status_code}")
            return False

        profile = get_resp.json()

        # Build set of ONLY the transient control tags
        control_tags = set()

        # Ensure episeerr_default exists and stays populated (used elsewhere,
        # e.g. resolve_rule_from_tags) but is NOT bound to the delay profile -
        # it's a real rule tag, not a workflow marker.
        create_episeerr_default_tag()

        # 1. episeerr_select
        select_id = create_episeerr_select_tag()
        if select_id:
            control_tags.add(select_id)
            logger.debug(f"Added episeerr_select (ID: {select_id})")
        else:
            logger.warning("Could not create/find episeerr_select tag")

        # 2. episeerr_delay
        delay_id = get_or_create_rule_tag_id('delay')
        if delay_id:
            control_tags.add(delay_id)
            logger.debug(f"Added episeerr_delay (ID: {delay_id})")
        else:
            logger.warning("Could not create/find episeerr_delay tag")

        # Update profile with ONLY these control tags
        profile['tags'] = list(control_tags)
        put_resp = http.put(
            f"{SONARR_URL}/api/v3/delayprofile/{profile_id}",
            headers=headers,
            json=profile
        )

        if put_resp.ok:
            logger.info(f"✓ Updated delay profile with {len(control_tags)} control tags (select, delay)")
            logger.info(f"  Control tag IDs: {sorted(control_tags)}")
            return True
        else:
            logger.error(f"Failed to update delay profile: {put_resp.text}")
            return False

    except Exception as e:
        logger.error(f"Delay profile control tag update failed: {str(e)}")
        return False


def update_delay_with_all_episeerr_tags(config=None):
    """
    DEPRECATED - Use update_delay_profile_with_control_tags() instead.
    
    This function maintained for backward compatibility. The new system only adds
    control tags (default, select, delay) to the delay profile instead of all 
    rule tags, allowing immediate downloads after processing.
    """
    logger.info("Note: update_delay_with_all_episeerr_tags() now uses control tags only")
    return update_delay_profile_with_control_tags()





def get_series_from_sonarr(series_id):
    """
    Fetch series data from Sonarr API.
    
    Args:
        series_id: Sonarr series ID
        
    Returns:
        dict: Series data or None if failed/not found
    """
    try:
        headers = get_sonarr_headers()
        response = http.get(
            f"{SONARR_URL}/api/v3/series/{series_id}",
            headers=headers,
            timeout=10
        )
        
        if response.ok:
            return response.json()
        elif response.status_code == 404:
            # Series doesn't exist - this is normal when series are deleted
            logger.debug(f"Series {series_id} not found in Sonarr (404)")
            return None
        else:
            logger.error(f"Failed to get series {series_id}: {response.status_code}")
            return None
            
    except requests.exceptions.ConnectionError:
        logger.warning(f"Sonarr not reachable - skipping series {series_id} lookup")
        return None
    except Exception as e:
        logger.error(f"Error getting series {series_id}: {str(e)}")
        return None


def update_series_in_sonarr(series):
    """
    Update series in Sonarr (typically for tag changes).
    
    Args:
        series: Full series object from Sonarr
        
    Returns:
        bool: True if successful, False otherwise
    """
    try:
        headers = get_sonarr_headers()
        response = http.put(
            f"{SONARR_URL}/api/v3/series/{series['id']}",
            headers=headers,
            json=series,
            timeout=10
        )
        
        if response.ok:
            logger.debug(f"Updated series {series['id']} in Sonarr")
            return True
        else:
            logger.error(f"Failed to update series {series['id']}: {response.status_code}")
            return False
            
    except Exception as e:
        logger.error(f"Error updating series: {str(e)}")
        return False


def sync_rule_tag_to_sonarr(series_id, new_rule_name):
    """
    Update Sonarr tags to reflect rule assignment.
    - Remove ALL episeerr_* tags (except episeerr_select/default)
    - Add episeerr_<new_rule_name> tag
    - Leave all other user tags untouched
    
    Args:
        series_id: Sonarr series ID
        new_rule_name: Name of the rule to assign
        
    Returns:
        bool: True if successful, False otherwise
    """
    try:
        # Get current series data
        series = get_series_from_sonarr(series_id)
        if not series:
            logger.debug(f"Series {series_id} not found for tag sync (likely deleted)")
            return False
        
        # Get tag mapping
        tag_mapping = get_tag_mapping()
        if not tag_mapping:
            logger.warning("Could not get tag mapping - proceeding without it")
            tag_mapping = {}
        
        # Get current tags
        current_tags = series.get('tags', [])
        updated_tags = []

        # Remove all episeerr_* tags (except episeerr_select which needs special handling)
        for tag_id in current_tags:
            # A tag_id entirely absent from a non-empty tag_mapping no longer
            # exists in Sonarr at all - a dangling reference (e.g. a tag
            # deleted out from under a series by a rename/delete-recreate
            # race, since Sonarr's series PUT doesn't validate submitted tag
            # IDs). Indistinguishable from "a real foreign tag" by label, so
            # only strip it when tag_mapping actually came back with other
            # real tags - an empty mapping more likely means the fetch itself
            # failed, and wiping every tag on that guess would be worse than
            # leaving a dangling one in place.
            if tag_mapping and tag_id not in tag_mapping:
                logger.info(f"Removing dangling tag ID {tag_id} from series {series_id} (no longer exists in Sonarr)")
                continue

            tag_name = tag_mapping.get(tag_id, '').lower()

            # Keep if:
            # - Not an episeerr_ tag (user tags like 1080p, anime, etc.)
            # - OR is episeerr_select (needs special handling in webhook, removed separately)
            # Remove: episeerr_<old_rulename> (old assignment, including episeerr_default
            # if this series is moving off the default rule)
            if not is_episeerr_tag(tag_name) or tag_name in ('episeerr_select', 'episeerr-select'):
                updated_tags.append(tag_id)
            else:
                logger.debug(f"Removing tag '{tag_name}' from series {series_id}")
        
        # Add new rule tag
        new_tag_id = get_or_create_rule_tag_id(new_rule_name)
        if new_tag_id:
            if new_tag_id not in updated_tags:
                updated_tags.append(new_tag_id)
                logger.info(f"Added tag 'episeerr_{new_rule_name}' to series {series_id}")
        else:
            logger.error(f"Failed to get/create tag for rule '{new_rule_name}'")
            return False
        
        # Sonarr's own monitorNewItems ("all" by default) independently monitors
        # any episode a metadata refresh adds to an already-monitored season -
        # regardless of whether Episeerr's rule actually wants it. Episeerr's
        # own reconcile_future_seasons (daily) and watch-event logic already
        # decide what should be monitored; monitorNewItems only ever conflicts
        # with that, never helps it (GitHub issue #93 - live-confirmed on
        # three real shows, root cause traced to reconcile_future_seasons'
        # premiere-catch and last_season+1 deferral both leaving a season
        # monitored/deferred with nothing else protecting it from Sonarr's own
        # auto-monitor in the meantime). Every Episeerr-managed series gets
        # this turned off here, the same place its rule tag gets synced.
        series['monitorNewItems'] = 'none'

        # Update series with new tags
        series['tags'] = updated_tags
        return update_series_in_sonarr(series)
        
    except Exception as e:
        logger.error(f"Error syncing rule tag for series {series_id}: {str(e)}")
        return False


def ensure_monitor_new_items_off(series_id, series_data=None):
    """
    One-time-per-series fix for GitHub issue #93: sync_rule_tag_to_sonarr sets
    monitorNewItems='none' on assignment/reassignment, but a series whose tag
    already matches config never goes through that function again, so existing
    installs never get swept (confirmed live: 100/101 managed series still on
    Sonarr's 'all' default two days after upgrading, per issue #93 follow-up).
    Called from reconcile_series_drift's no-op ('matches') branch, which the
    daily reconciliation sweep hits for every managed series.

    Args:
        series_id: Sonarr series ID
        series_data: Pre-fetched series dict (avoids a redundant API call in
            bulk loops that already have it)

    Returns:
        bool: True if a change was written, False if already correct or failed
    """
    try:
        series = series_data if series_data is not None else get_series_from_sonarr(series_id)
        if not series:
            return False
        if series.get('monitorNewItems') == 'none':
            return False
        series['monitorNewItems'] = 'none'
        return update_series_in_sonarr(series)
    except Exception as e:
        logger.error(f"Error disabling monitorNewItems for series {series_id}: {str(e)}")
        return False


def remove_all_episeerr_tags(series_id):
    """
    Remove all episeerr_* tags from a series (used when unassigning).
    
    Args:
        series_id: Sonarr series ID
        
    Returns:
        bool: True if successful, False otherwise
    """
    try:
        series = get_series_from_sonarr(series_id)
        if not series:
            return False
        
        tag_mapping = get_tag_mapping()
        current_tags = series.get('tags', [])
        
        # Keep only non-episeerr tags
        updated_tags = [
            tag_id for tag_id in current_tags
            if not is_episeerr_tag(tag_mapping.get(tag_id, ''))
        ]
        
        if len(updated_tags) != len(current_tags):
            series['tags'] = updated_tags
            logger.info(f"Removed episeerr tags from series {series_id}")
            return update_series_in_sonarr(series)
        
        return True
        
    except Exception as e:
        logger.error(f"Error removing episeerr tags from series {series_id}: {str(e)}")
        return False


def validate_series_tag(series_id, expected_rule, series_data=None, config=None):
    """
    Check if series tag matches expected rule in config.
    Handles multiple episeerr_* tags (logs error, auto-fixes to config rule).

    Args:
        series_id: Sonarr series ID
        expected_rule: Rule name from config
        series_data: Pre-fetched series dict (avoids redundant API call in bulk loops)
        config: Episeerr config, needed to resolve episeerr_default through
            config['default_rule'] (see resolve_rule_from_tags). Falls back to
            treating 'default' as a literal rule name if omitted - only
            correct for installs where the default rule actually is named
            "default", so pass config when you have it.

    Returns:
        tuple: (matches: bool, actual_tag_rule: str or None)
    """
    try:
        series = series_data if series_data is not None else get_series_from_sonarr(series_id)
        if not series:
            return (False, None)

        tag_mapping = get_tag_mapping()

        # Find all episeerr_* tags (excluding special ones)
        episeerr_tags = []
        for tag_id in series.get('tags', []):
            tag_name = tag_mapping.get(tag_id, '')
            if is_episeerr_tag(tag_name):
                rule_name = strip_episeerr_prefix(tag_name)
                # Skip select - transient workflow marker, not a rule tag.
                # 'default' IS a real rule tag (the shipped default rule),
                # but resolved dynamically through config['default_rule']
                # rather than treated as a literal rule name - same as
                # resolve_rule_from_tags, so a renamed default rule is still
                # recognized correctly here.
                if rule_name == 'select':
                    continue
                if rule_name == 'default' and config is not None:
                    rule_name = config.get('default_rule', 'default')
                episeerr_tags.append(rule_name)
        
        # No rule tags found
        if len(episeerr_tags) == 0:
            return (False, None)
        
        # Multiple rule tags (ERROR STATE)
        elif len(episeerr_tags) > 1:
            logger.error(f"Series {series_id} has multiple episeerr tags: {episeerr_tags}")
            # Auto-fix to expected rule
            sync_rule_tag_to_sonarr(series_id, expected_rule)
            return (False, expected_rule)
        
        # Single rule tag (NORMAL STATE)
        else:
            actual_rule = episeerr_tags[0]
            # Case-insensitive AND hyphen/underscore-tolerant (episeerr#104) -
            # a Sonarr-v5-safe tag sanitizes 'one_at_a_time' to 'one-at-a-time',
            # which must still match the real config rule name here.
            matches = (actual_rule.lower().replace('-', '_') == expected_rule.lower().replace('-', '_'))
            return (matches, actual_rule)
            
    except Exception as e:
        logger.error(f"Error validating series tag for {series_id}: {str(e)}")
        return (False, None)
    



def reconcile_series_drift(series_id, config, series_data=None):
    """
    Check and correct rule/tag alignment for a single series.

    Mutates *config* in-place.  Caller is responsible for calling save_config()
    when modified=True (allows bulk callers to batch one save).

    Cases handled:
      - Tag matches config           → no-op
      - Tag differs from config      → move series in config to match tag (tag wins)
      - No episeerr tag on series    → restore tag from config (config wins)
      - Series not in config at all  → recover from orphaned Sonarr tag if present

    Args:
        series_id: Sonarr series ID
        config: Episeerr config dict (mutated in-place)
        series_data: Pre-fetched series dict (avoids redundant API call in bulk loops)

    Returns:
        (final_rule: str | None, modified: bool)
    """
    import time as _time
    series_id_str = str(series_id)

    # Find which rule config currently says this series belongs to
    config_rule = None
    for rule_name, rule_details in config['rules'].items():
        if series_id_str in rule_details.get('series', {}):
            config_rule = rule_name
            break

    if config_rule:
        matches, actual_tag_rule = validate_series_tag(series_id, config_rule, series_data=series_data, config=config)
        if matches:
            ensure_monitor_new_items_off(series_id, series_data=series_data)
            return config_rule, False

        if actual_tag_rule:
            # Drift: user changed tag in Sonarr → move config to match
            actual_rule = next(
                (rn for rn in config['rules'] if rn.lower() == actual_tag_rule.lower()), None
            )
            if actual_rule:
                series_data = config['rules'][config_rule]['series'].pop(series_id_str)
                config['rules'][actual_rule].setdefault('series', {})[series_id_str] = series_data
                sync_rule_tag_to_sonarr(series_id, actual_rule)
                logger.warning(f"Drift: series {series_id} moved {config_rule} → {actual_rule}")
                return actual_rule, True
            else:
                logger.error(f"Drift target rule '{actual_tag_rule}' not found in config for series {series_id}")
                return config_rule, False
        else:
            # No episeerr rule tag at all → restore from config
            sync_rule_tag_to_sonarr(series_id, config_rule)
            logger.warning(f"No tag on series {series_id} → restored episeerr_{config_rule}")
            return config_rule, False

    else:
        # Series not in config — check for an orphaned episeerr tag in Sonarr.
        # Uses the same resolution as the live SeriesAdd webhook and the
        # episeerr_delay sweep (resolve_rule_from_tags) so an episeerr_default
        # tag resolves through config['default_rule'] here too, instead of
        # only matching a rule literally named "default".
        series = series_data if series_data is not None else get_series_from_sonarr(series_id)
        if not series:
            return None, False

        tag_mapping = get_tag_mapping()
        actual_rule, is_select_request = resolve_rule_from_tags(
            series.get('tags', []), tag_mapping, config
        )
        if is_select_request or not actual_rule:
            return None, False

        config['rules'][actual_rule].setdefault('series', {})[series_id_str] = {
            'activity_date': int(_time.time())
        }
        logger.info(f"Orphaned: series {series_id} added to '{actual_rule}' via Sonarr tag")
        return actual_rule, True


def cancel_queued_downloads_for_series(series_id):
    """Remove any queued/downloading Sonarr grabs for a series - used before
    applying initial rule selection to a series that may have started
    grabbing everything while episeerr_delay's hold was somehow bypassed or
    already expired (e.g. Episeerr was down long enough that the delay
    profile's own timer ran out before this caught it)."""
    try:
        headers = get_sonarr_headers()
        resp = http.get(f"{SONARR_URL}/api/v3/queue",
                         headers=headers, params={'seriesId': series_id, 'pageSize': 200}, timeout=15)
        if not resp.ok:
            logger.warning(f"Failed to get Sonarr queue for series {series_id}: {resp.status_code}")
            return 0
        records = resp.json().get('records', [])
        cancelled = 0
        for record in records:
            queue_id = record.get('id')
            if not queue_id:
                continue
            del_resp = http.delete(
                f"{SONARR_URL}/api/v3/queue/{queue_id}",
                headers=headers,
                params={'removeFromClient': 'true', 'blocklist': 'false'},
                timeout=15,
            )
            if del_resp.ok:
                cancelled += 1
            else:
                logger.warning(f"Failed to cancel queue item {queue_id} for series {series_id}: {del_resp.status_code}")
        if cancelled:
            logger.info(f"Cancelled {cancelled} queued download(s) for series {series_id}")
        return cancelled
    except Exception as e:
        logger.error(f"Error cancelling queued downloads for series {series_id}: {e}")
        return 0


def episodes_already_in_sonarr_queue(series_id, headers=None):
    """
    Episode ids currently queued/downloading in Sonarr for this series right
    now. Used to avoid firing a redundant search for episodes some other path
    already grabbed moments earlier - most commonly Jellyseerr/Overseerr's own
    direct Sonarr add-and-search, which happens entirely outside episeerr and
    completes before the SeriesAdd webhook even reaches episeerr (episeerr#117:
    reporter traced their "1 request, 2 downloads" case to exactly this - Seerr
    requests and searches, Sonarr's SeriesAdd webhook fires to episeerr, and
    episeerr's own initial-rule-selection searched the same episodes again
    seconds later, no indexer race required).
    """
    try:
        if headers is None:
            headers = get_sonarr_headers()
        resp = http.get(
            f"{SONARR_URL}/api/v3/queue/details",
            headers=headers, params={'seriesId': series_id}, timeout=15,
        )
        if not resp.ok:
            return set()
        data = resp.json()
        records = data if isinstance(data, list) else (data or {}).get('records', [])
        return {r.get('episodeId') for r in records if r.get('episodeId')}
    except Exception as e:
        logger.warning(f"[dup-grab guard] queue lookup failed for series {series_id}: {e}")
        return set()


def reconcile_duplicate_grabs(series_id, episode_ids=None, delay_seconds=25):
    """
    Runs in the background a short time after episeerr fires a SeasonSearch/
    EpisodeSearch command (initial rule assignment / new-series intake only -
    not watch-triggered re-searches). Episeerr always sends exactly one search
    command; this guards against what Sonarr itself then does with it.

    Known Sonarr-side race (episeerr#117): a single search command queries
    multiple indexers in parallel, and if two season-pack (or episode)
    releases both satisfy the same missing episodes, Sonarr can grab both
    before the first grab updates its own "no longer wanted" state - episeerr
    never gets a say, this happens entirely inside Sonarr's decision engine.
    Cosmetic to Sonarr's own library (it only keeps one file per episode on
    import) but a real transient bandwidth/disk hit, and the loser can sit
    undeleted in the download client if "remove completed downloads" isn't
    configured there.

    Fires once, after Sonarr's grabs have had time to land, and cancels every
    download but the earliest-grabbed one for any set of episodes more than
    one download claims.
    """
    def _run():
        time.sleep(delay_seconds)
        try:
            headers = get_sonarr_headers()
            resp = http.get(
                f"{SONARR_URL}/api/v3/queue/details",
                headers=headers, params={'seriesId': series_id}, timeout=15,
            )
            if not resp.ok:
                logger.warning(f"[dup-grab guard] queue check failed for series {series_id}: {resp.status_code}")
                return
            data = resp.json()
            records = data if isinstance(data, list) else (data or {}).get('records', [])
            if episode_ids:
                wanted = set(episode_ids)
                records = [r for r in records if r.get('episodeId') in wanted]
            if not records:
                return

            by_download = {}
            for r in records:
                did = r.get('downloadId')
                qid = r.get('id')
                if not did or not qid:
                    continue
                entry = by_download.setdefault(did, {'episodes': set(), 'added': r.get('added') or '', 'queue_ids': [], 'title': r.get('title'), 'protocol': r.get('protocol')})
                entry['episodes'].add(r.get('episodeId'))
                entry['queue_ids'].append(qid)

            if len(by_download) < 2:
                return  # nothing competing

            episode_to_downloads = {}
            for did, info in by_download.items():
                for ep in info['episodes']:
                    episode_to_downloads.setdefault(ep, set()).add(did)

            competing = {did for dids in episode_to_downloads.values() if len(dids) > 1 for did in dids}
            if len(competing) < 2:
                return

            ranked = sorted(competing, key=lambda d: by_download[d]['added'])
            keep, cancel = ranked[0], ranked[1:]
            logger.info(
                f"[dup-grab guard] series {series_id}: Sonarr grabbed {len(competing)} competing "
                f"releases for the same episodes - keeping '{by_download[keep]['title']}', "
                f"cancelling {len(cancel)} duplicate(s)"
            )
            for did in cancel:
                # Torrents aren't auto-cancelled: on a private tracker, aborting a
                # snatched-but-never-seeded download is a classic Hit-and-Run
                # trigger (episeerr#117 comment). Usenet has no such penalty.
                if by_download[did].get('protocol') == 'torrent':
                    logger.warning(
                        f"[dup-grab guard] series {series_id}: duplicate torrent grab "
                        f"'{by_download[did]['title']}' left alone (private-tracker Hit-and-Run risk) "
                        f"- cancel it yourself if your tracker allows it"
                    )
                    continue
                for qid in by_download[did]['queue_ids']:
                    cancel_download(qid, headers)
                logger.info(f"[dup-grab guard] Cancelled duplicate grab '{by_download[did]['title']}' (series {series_id})")
        except Exception as e:
            logger.warning(f"[dup-grab guard] reconcile failed for series {series_id}: {e}")

    threading.Thread(target=_run, daemon=True).start()


def ensure_series_tracked_under_rule(series_id, rule_name, config):
    """
    First-time bookkeeping for a series newly assigned to a rule: add it to
    config['rules'][rule_name]['series'] and sync the actual episeerr_<rule>
    tag to Sonarr. No-op if already tracked there. Mutates config in place;
    caller doesn't need to save it separately - this saves it itself only
    when it actually adds the series (matches the original inline behavior).
    """
    series_id_str = str(series_id)
    target_rule = config['rules'][rule_name]
    target_rule.setdefault('series', {})
    series_dict = target_rule['series']

    if series_id_str in series_dict:
        return

    from episeerr import save_config
    series_dict[series_id_str] = {'activity_date': None}
    save_config(config)
    try:
        sync_rule_tag_to_sonarr(series_id, rule_name)
        logger.info(f"Synced tag episeerr_{rule_name} for series {series_id}")
    except Exception as e:
        logger.error(f"Tag sync failed for series {series_id}: {e}")


def detect_future_only_add(series_id, headers):
    """
    Sonarr's add-time monitor choice, read back from the episodes before the
    SeriesAdd handler unmonitors them (Sonarr has already applied it and
    cleared addOptions by then). Returns None for a normal add (some aired
    episode monitored, or nothing has aired yet). When aired episodes exist but
    none are monitored ("Future episodes", "None", ...), returns:
      {'last_season', 'last_episode'} - the latest aired episode, treated as
                                        watched so the rule starts after it
      'monitor_ids'                    - the unaired episodes Sonarr monitored
    """
    try:
        resp = http.get(f"{SONARR_URL}/api/v3/episode?seriesId={series_id}", headers=headers)
        if not resp.ok:
            return None
        now = datetime.now(timezone.utc)

        def aired(ep):
            raw = ep.get('airDateUtc')
            if not raw:
                return False
            try:
                return datetime.fromisoformat(raw.replace('Z', '+00:00')) <= now
            except Exception:
                return False

        eps = sorted(
            (e for e in resp.json() if e.get('seasonNumber', 0) > 0),
            key=lambda e: (e['seasonNumber'], e['episodeNumber']),
        )
        aired_eps = [e for e in eps if aired(e)]
        if not aired_eps or any(e.get('monitored') for e in aired_eps):
            return None
        last = aired_eps[-1]
        return {
            'last_season': last['seasonNumber'],
            'last_episode': last['episodeNumber'],
            'monitor_ids': [e['id'] for e in eps if e.get('monitored') and not aired(e)],
        }
    except Exception as e:
        logger.error(f"detect_future_only_add failed for series {series_id}: {e}")
        return None


def apply_initial_rule_selection(series_id, series_title, rule_name, config, starting_season=1, future_only=None):
    """
    Apply a rule's initial episode selection to a series newly under
    Episeerr's management: ensure it's tracked under the rule, process
    always_have, monitor + optionally search the get_type/get_count
    selection, then release the episeerr_delay hold if present so future
    downloads for this series aren't delayed forever.

    Shared by two callers so they can never drift out of sync:
    - webhooks.py's live SeriesAdd handler (the normal, fast path)
    - reconcile.py's startup sweep for series still carrying episeerr_delay,
      which only happens when that live webhook was missed entirely (down,
      restarting) - the delay tag is the unambiguous signal for that, since
      the live path always removes it once it finishes.

    Returns True if selection was applied without a hard failure (individual
    monitor/search/tag-removal API errors are logged, not raised).
    """
    try:
        ensure_series_tracked_under_rule(series_id, rule_name, config)
        headers = get_sonarr_headers()
        rule_config = config['rules'][rule_name]
        get_type = rule_config.get('get_type', 'episodes')
        get_count = rule_config.get('get_count', 1)
        action_option = rule_config.get('action_option', 'monitor')
        series_id_str = str(series_id)

        # Added in Sonarr with only future episodes monitored (see
        # detect_future_only_add): don't start the rule at S1E1. Record the latest
        # aired episode as where the user is, so reconcile_future_seasons treats a
        # new season as "finale already watched" and catches its premiere, and keep
        # only the unaired episodes Sonarr chose (first get_count for episode
        # rules). Nothing is searched - none of it has aired.
        if future_only:
            from episeerr import load_config as _load_config, save_config as _save_config
            _cfg = _load_config()
            _sd = _cfg['rules'][rule_name].setdefault('series', {}).setdefault(series_id_str, {'activity_date': None})
            _sd['last_season'] = future_only['last_season']
            _sd['last_episode'] = future_only['last_episode']
            _save_config(_cfg)
            config['rules'][rule_name]['series'][series_id_str] = _sd

            monitor_ids = list(future_only.get('monitor_ids') or [])
            if get_type == 'episodes' and get_count is not None:
                monitor_ids = monitor_ids[:get_count]
            if monitor_ids:
                resp = http.put(
                    f"{SONARR_URL}/api/v3/episode/monitor",
                    headers=headers,
                    json={"episodeIds": monitor_ids, "monitored": True},
                )
                if not resp.ok:
                    logger.error(f"Failed to monitor future episodes for {series_title}: {resp.text}")
            logger.info(
                f"✓ {series_title}: future-only add - tracked as watched through "
                f"S{future_only['last_season']}E{future_only['last_episode']}, "
                f"monitored {len(monitor_ids)} unaired episode(s), no search"
            )

        # Process always_have FIRST (additive on top of get_type, runs after unmonitor)
        always_have = '' if future_only else rule_config.get('always_have', '')
        skip_get_count = bool(future_only)
        if always_have:
            try:
                import media_processor
                media_processor.process_always_have(series_id, always_have, starting_season=starting_season)
            except Exception as e:
                logger.error(f"always_have processing failed for series {series_id}: {e}")

            # If process_always_have set any season to held, suppress get_count processing
            # (mirrors the activation gate in process_episodes_for_webhook)
            from episeerr import load_config as _load_config
            _fresh = _load_config()
            _series_data = _fresh.get('rules', {}).get(rule_name, {}).get('series', {}).get(series_id_str, {})
            if any(v == 'held' for v in _series_data.get('activation_seasons', {}).values()):
                skip_get_count = True
                logger.info(f"Series {series_id} has held season(s) - skipping get_count processing")

        if not skip_get_count:
            logger.info(f"Executing rule '{rule_name}' with get_type '{get_type}', get_count '{get_count}' starting from Season {starting_season}")

            episodes_response = http.get(f"{SONARR_URL}/api/v3/episode?seriesId={series_id}", headers=headers)
            if not episodes_response.ok:
                logger.error(f"Failed to get episodes for series {series_id}: {episodes_response.text}")
                return False

            all_episodes = episodes_response.json()
            requested_season_episodes = sorted(
                [ep for ep in all_episodes if ep.get('seasonNumber') == starting_season],
                key=lambda x: x.get('episodeNumber', 0)
            )

            if not requested_season_episodes:
                logger.warning(f"No Season {starting_season} episodes found for {series_title}")
            else:
                episodes_to_monitor = []

                if get_type == 'all':
                    episodes_to_monitor = [
                        ep['id'] for ep in all_episodes
                        if ep.get('seasonNumber') >= starting_season
                    ]
                    logger.info(f"Monitoring all episodes from Season {starting_season} onward")

                elif get_type == 'seasons':
                    # get_count=0 must mean "don't get anything" (newly
                    # reachable since a form submission of 0 no longer gets
                    # silently rewritten to 1 at save time), not fall back to
                    # 1 like `get_count or 1` did.
                    num_seasons = get_count if get_count is not None else 1
                    episodes_to_monitor = [
                        ep['id'] for ep in all_episodes
                        if starting_season <= ep.get('seasonNumber') < (starting_season + num_seasons)
                    ]
                    logger.info(f"Monitoring {num_seasons} season(s) starting from Season {starting_season} ({len(episodes_to_monitor)} episodes)")

                else:  # episodes
                    try:
                        num_episodes = get_count if get_count is not None else 1
                        episodes_to_monitor = [ep['id'] for ep in requested_season_episodes[:num_episodes]]
                        logger.info(f"Monitoring first {len(episodes_to_monitor)} episodes of Season {starting_season}")
                    except (ValueError, TypeError):
                        episodes_to_monitor = [requested_season_episodes[0]['id']] if requested_season_episodes else []
                        logger.warning("Invalid get_count, defaulting to first episode")

                if episodes_to_monitor:
                    monitor_response = http.put(
                        f"{SONARR_URL}/api/v3/episode/monitor",
                        headers=headers,
                        json={"episodeIds": episodes_to_monitor, "monitored": True}
                    )

                    if monitor_response.ok:
                        logger.info(f"✓ Monitored {len(episodes_to_monitor)} episodes for {series_title}")

                        if action_option == 'search':
                            # episeerr#117: a direct Jellyseerr/Overseerr add already
                            # searches Sonarr itself, before the SeriesAdd webhook that
                            # lands here even fires - searching again here would grab
                            # the same episodes a second time. Skip whatever's already
                            # covered (on disk or already queued/downloading).
                            already_covered = {ep['id'] for ep in all_episodes if ep.get('hasFile')}
                            already_covered |= episodes_already_in_sonarr_queue(series_id, headers=headers)

                            search_json = None
                            if get_type == 'seasons':
                                first_ep_response = http.get(
                                    f"{SONARR_URL}/api/v3/episode/{episodes_to_monitor[0]}", headers=headers
                                )
                                if first_ep_response.ok:
                                    season_number = first_ep_response.json().get('seasonNumber')
                                    season_ep_ids = [ep['id'] for ep in all_episodes if ep.get('seasonNumber') == season_number]
                                    if season_ep_ids and all(eid in already_covered for eid in season_ep_ids):
                                        logger.info(f"Season {season_number} already covered (on disk/queued) - skipping redundant search")
                                    else:
                                        logger.info(f"Searching for season pack for Season {season_number}")
                                        search_json = {"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": season_number}
                                else:
                                    search_json = {"name": "EpisodeSearch", "episodeIds": episodes_to_monitor}
                            else:
                                _still_needed = [eid for eid in episodes_to_monitor if eid not in already_covered]
                                if not _still_needed:
                                    logger.info("All requested episodes already covered (on disk/queued) - skipping redundant search")
                                else:
                                    search_json = {"name": "EpisodeSearch", "episodeIds": _still_needed}

                            if search_json is not None:
                                search_response = http.post(f"{SONARR_URL}/api/v3/command", headers=headers, json=search_json)
                                if search_response.ok:
                                    search_type = "season pack" if get_type == 'seasons' else "episodes"
                                    logger.info(f"✓ Started search for {search_type}")
                                    reconcile_duplicate_grabs(series_id, episode_ids=episodes_to_monitor)
                                else:
                                    logger.error(f"Failed to search: {search_response.text}")
                    else:
                        logger.error(f"Failed to monitor episodes: {monitor_response.text}")
                else:
                    logger.warning(f"No episodes to monitor for {series_title}")

        # Remove episeerr_delay tag to allow immediate downloads going forward
        try:
            delay_tag_id = get_or_create_rule_tag_id('delay')
            if delay_tag_id:
                series_refresh_resp = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers)
                if series_refresh_resp.ok:
                    fresh_series = series_refresh_resp.json()
                    current_tags = fresh_series.get('tags', [])
                    if delay_tag_id in current_tags:
                        current_tags.remove(delay_tag_id)
                        fresh_series['tags'] = current_tags
                        update_resp = http.put(f"{SONARR_URL}/api/v3/series", headers=headers, json=fresh_series)
                        if update_resp.ok:
                            logger.info("✓ Removed episeerr_delay tag - downloads can proceed immediately")
                        else:
                            logger.error(f"Failed to remove delay tag: {update_resp.text}")
                    else:
                        logger.debug("episeerr_delay tag not present (already removed or never added)")
                else:
                    logger.error(f"Failed to refresh series data: {series_refresh_resp.status_code}")
            else:
                logger.warning("Could not get delay tag ID")
        except Exception as e:
            logger.error(f"Error removing delay tag: {str(e)}")

        return True
    except Exception as e:
        logger.error(f"apply_initial_rule_selection error for series {series_id}: {str(e)}", exc_info=True)
        return False


def unmonitor_series(series_id, headers):
    """Unmonitor all episodes in a series, and sync each season's own
    `monitored` flag to match (false) - the season flag is separate
    bookkeeping on the series object, not derived from episode state, so
    leaving it true after unmonitoring every episode inside it lets
    Sonarr's own RSS/upgrade search keep treating the season as wanted and
    silently re-grab everything the episode-level unmonitor was supposed to
    stop. See episeerr project memory 2026-09-04 (The Gentlemen S2 - a
    'finished' (get=0) rule reassignment left season flags stale and Sonarr
    grabbed a full season pack weeks later, unrelated to any episeerr rule
    logic firing again)."""
    try:
        # Get all episodes for the series
        episodes_response = http.get(
            f"{SONARR_URL}/api/v3/episode?seriesId={series_id}",
            headers=headers
        )

        if not episodes_response.ok:
            logger.error(f"Failed to get episodes. Status: {episodes_response.status_code}")
            return False

        episodes = episodes_response.json()
        all_episode_ids = [ep['id'] for ep in episodes]

        if all_episode_ids:
            unmonitor_response = http.put(
                f"{SONARR_URL}/api/v3/episode/monitor",
                headers=headers,
                json={"episodeIds": all_episode_ids, "monitored": False}
            )

            if not unmonitor_response.ok:
                logger.error(f"Failed to unmonitor episodes. Status: {unmonitor_response.status_code}")
                return False
            else:
                logger.info(f"Unmonitored all episodes in series ID {series_id}")
        else:
            logger.info(f"No episodes found for series ID {series_id}")

        series_response = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers)
        if series_response.ok:
            series = series_response.json()
            seasons = series.get('seasons', [])
            if any(s.get('monitored') for s in seasons):
                for s in seasons:
                    s['monitored'] = False
                series_update_response = http.put(
                    f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers, json=series
                )
                if series_update_response.ok:
                    logger.info(f"Unmonitored all seasons for series ID {series_id}")
                else:
                    logger.error(f"Failed to unmonitor seasons. Status: {series_update_response.status_code}")
        else:
            logger.error(f"Failed to fetch series {series_id} to sync season monitored flags")

        return True

    except Exception as e:
        logger.error(f"Error unmonitoring series: {str(e)}", exc_info=True)
        return False
    


def unmonitor_season(series_id, season_number, headers):
    """Unmonitor all episodes in a specific season."""
    try:
        # Get episodes for the specific season
        episodes_response = http.get(
            f"{SONARR_URL}/api/v3/episode?seriesId={series_id}&seasonNumber={season_number}",
            headers=headers
        )
        
        if not episodes_response.ok:
            logger.error(f"Failed to get episodes. Status: {episodes_response.status_code}")
            return False

        episodes = episodes_response.json()
        season_episode_ids = [ep['id'] for ep in episodes]
        
        if season_episode_ids:
            unmonitor_response = http.put(
                f"{SONARR_URL}/api/v3/episode/monitor",
                headers=headers,
                json={"episodeIds": season_episode_ids, "monitored": False}
            )
            
            if not unmonitor_response.ok:
                logger.error(f"Failed to unmonitor episodes. Status: {unmonitor_response.status_code}")
                return False
            else:
                logger.info(f"Unmonitored all episodes in series ID {series_id} season {season_number}")
                return True
        else:
            logger.info(f"No episodes found for series ID {series_id} season {season_number}")
            return True
            
    except Exception as e:
        logger.error(f"Error unmonitoring season: {str(e)}", exc_info=True)
        return False

def get_episode_info(episode_id, headers):
    """Get episode information from Sonarr API"""
    try:
        response = http.get(f"{SONARR_URL}/api/v3/episode/{episode_id}", headers=headers)
        if response.ok:
            return response.json()
        return None
    except Exception as e:
        logger.error(f"Error getting episode info: {str(e)}")
        return None

def get_series_title(series_id, headers):
    """Get series title from Sonarr API"""
    try:
        response = http.get(f"{SONARR_URL}/api/v3/series/{series_id}", headers=headers)
        if response.ok:
            return response.json().get('title', 'Unknown Series')
        return 'Unknown Series'
    except requests.exceptions.ConnectionError:
        logger.warning("Sonarr not reachable - cannot get series title")
        return 'Unknown Series'
    except Exception as e:
        logger.error(f"Error getting series title: {str(e)}")
        return 'Unknown Series'

def cancel_download(queue_id, headers):
    """Cancel a download in Sonarr's queue"""
    try:
        # Primary method: Bulk remove with client removal
        payload = {
            "ids": [queue_id],
            "removeFromClient": True,
            "removeFromDownloadClient": True
        }
        response = http.delete(f"{SONARR_URL}/api/v3/queue/bulk", headers=headers, json=payload)
        
        # If primary method fails, try alternative
        if not response.ok:
            logger.warning(f"Bulk removal failed for queue item {queue_id}. Trying alternative method.")
            response = http.delete(
                f"{SONARR_URL}/api/v3/queue/{queue_id}", 
                headers=headers,
                params={
                    "removeFromClient": "true"
                }
            )
        
        return response.ok
    except Exception as e:
        logger.error(f"Error cancelling download: {str(e)}")
        return False

def monitor_specific_episodes(series_id, season_number, episode_numbers, headers):
    """
    Monitor specific episodes in a series season.
    
    :param series_id: Sonarr series ID
    :param season_number: Season number
    :param episode_numbers: List of episode numbers to monitor
    :param headers: Sonarr API headers
    :return: True if successful, False otherwise
    """
    try:
        episodes_response = http.get(
            f"{SONARR_URL}/api/v3/episode?seriesId={series_id}",
            headers=headers
        )
        
        if not episodes_response.ok:
            logger.error(f"Failed to get episodes. Status: {episodes_response.status_code}")
            return False

        episodes = episodes_response.json()
        target_episodes = [
            ep for ep in episodes 
            if ep['seasonNumber'] == season_number and 
            ep['episodeNumber'] in episode_numbers
        ]
        
        if not target_episodes:
            logger.error(f"Target episodes {episode_numbers} not found in season {season_number}")
            return False
        
        monitor_episode_ids = [ep['id'] for ep in target_episodes]
        monitor_response = http.put(
            f"{SONARR_URL}/api/v3/episode/monitor",
            headers=headers,
            json={"episodeIds": monitor_episode_ids, "monitored": True}
        )
        
        if not monitor_response.ok:
            logger.error(f"Failed to monitor episodes. Status: {monitor_response.status_code}")
            return False
        else:
            logger.info(f"Monitoring episodes {episode_numbers} in season {season_number}")
            return True
    
    except Exception as e:
        logger.error(f"Error monitoring specific episodes: {str(e)}", exc_info=True)
        return False

def search_episodes(series_id, episode_ids, headers):
    """
    Trigger a search for specific episodes in Sonarr.
    
    :param series_id: Sonarr series ID
    :param episode_ids: List of episode IDs to search for
    :param headers: Sonarr API headers
    :return: True if successful, False otherwise
    """
    try:
        if not episode_ids:
            logger.error("No episode IDs provided for search")
            return False
            
        logger.info(f"Searching for episodes: {episode_ids}")
            
        search_payload = {
            "name": "EpisodeSearch",
            "episodeIds": episode_ids
        }
        
        search_response = http.post(
            f"{SONARR_URL}/api/v3/command",
            headers=headers,
            json=search_payload
        )
        
        if search_response.ok:
            logger.info(f"Triggered search for episodes {episode_ids}")
            return True
        else:
            logger.error(f"Failed to trigger search. Status: {search_response.status_code}")
            logger.error(f"Response content: {search_response.text}")
            return False
            
    except Exception as e:
        logger.error(f"Error searching for episodes: {str(e)}", exc_info=True)
        return False

def get_series_episodes(series_id, season_number, headers):
    """
    Get all episodes for a specific series and season.
    
    :param series_id: Sonarr series ID
    :param season_number: Season number
    :param headers: Sonarr API headers
    :return: List of episodes or empty list on failure
    """
    try:
        episodes_response = http.get(
            f"{SONARR_URL}/api/v3/episode?seriesId={series_id}&seasonNumber={season_number}",
            headers=headers
        )
        
        if not episodes_response.ok:
            logger.error(f"Failed to get episodes. Status: {episodes_response.status_code}")
            return []

        return episodes_response.json()
        
    except requests.exceptions.ConnectionError:
        logger.warning("Sonarr not reachable - cannot get series episodes")
        return []
    except Exception as e:
        logger.error(f"Error getting series episodes: {str(e)}", exc_info=True)
        return []

def get_overseerr_headers():
    """Get headers for Overseerr API requests."""
    api_key = os.getenv('OVERSEERR_API_KEY') or os.getenv('JELLYSEERR_API_KEY')
    return {
        'X-Api-Key': api_key,
        'Content-Type': 'application/json',
        'Accept': 'application/json'
    }

def delete_overseerr_request(request_id):
    """
    Delete a specific request in Overseerr/Jellyseerr.
    
    :param request_id: ID of the request to delete
    :return: True if successful, False otherwise
    """
    try:
        # Try Overseerr URL first, then Jellyseerr URL as fallback
        overseerr_url = normalize_url(os.getenv('OVERSEERR_URL')) or normalize_url(os.getenv('JELLYSEERR_URL'))
        
        # Check if URL is configured
        if not overseerr_url:
            logger.warning(f"No Overseerr/Jellyseerr URL configured - skipping deletion of request {request_id}")
            return True  # Return True to allow processing to continue
            
        headers = get_overseerr_headers()
        
        # Log the deletion attempt
        logger.info(f"Attempting to delete Jellyseerr request {request_id}")
        logger.debug(f"Overseerr headers: {headers}")

        delete_response = http.delete(
            f"{overseerr_url}/api/v1/request/{request_id}",
            headers=headers
        )
        
        # Log full response for debugging
        logger.debug(f"Delete Request Response Status: {delete_response.status_code}")
        try:
            response_json = delete_response.json()
            logger.debug(f"Delete Request Response JSON: {json.dumps(response_json, indent=2)}")
        except ValueError:
            logger.debug(f"Delete Request Response Text: {delete_response.text}")
        
        if delete_response.ok or delete_response.status_code == 404:
            # 404 means the request was already deleted
            logger.info(f"Successfully deleted or request not found: {request_id}")
            return True
        else:
            logger.error(f"Failed to delete request {request_id}. Status: {delete_response.status_code}")
            return False
    
    except Exception as e:
        logger.error(f"Error deleting Jellyseerr request: {str(e)}", exc_info=True)
        return False

def process_episode_selection(series_id, episode_numbers):
    """
    Fixed version that properly handles the season information
    """
    try:
        series_id = int(series_id)
        headers = get_sonarr_headers()
        
        # Get series info
        series_response = http.get(
            f"{SONARR_URL}/api/v3/series/{series_id}",
            headers=headers
        )
        
        if not series_response.ok:
            logger.error(f"Failed to get series. Status: {series_response.status_code}")
            return False
            
        series = series_response.json()
        
        # Check pending_selections for season info
        season_number = None
        if str(series_id) in pending_selections:
            season_number = pending_selections[str(series_id)]['season']
        
        # If not in pending_selections, look through requests directory
        if season_number is None:
            for filename in os.listdir(REQUESTS_DIR):
                if filename.endswith('.json'):
                    try:
                        with open(os.path.join(REQUESTS_DIR, filename), 'r') as f:
                            request_data = json.load(f)
                            if request_data.get('series_id') == series_id:
                                season_number = request_data.get('season')
                                logger.info(f"Found season {season_number} from request file for series {series_id}")
                                break
                    except Exception as e:
                        logger.error(f"Error reading request file: {str(e)}")
        
        # Final fallback - get the latest season from Sonarr
        if season_number is None:
            seasons_response = http.get(
                f"{SONARR_URL}/api/v3/series/{series_id}",
                headers=headers
            )
            
            if seasons_response.ok:
                series_data = seasons_response.json()
                if 'seasons' in series_data and series_data['seasons']:
                    # Get the highest season number
                    seasons = sorted([s.get('seasonNumber', 0) for s in series_data['seasons']])
                    if seasons:
                        season_number = seasons[-1]
                        logger.info(f"Using latest season {season_number} for series {series_id}")
        
        if season_number is None:
            logger.error(f"Could not determine season for series {series_id}")
            return False
        
        logger.info(f"Processing episode selection for {series['title']} Season {season_number}: {episode_numbers}")
        
        # Store in pending_selections for processing
        pending_selections[str(series_id)] = {
            'title': series['title'],
            'season': season_number,
            'episodes': [],
            'selected_episodes': set(episode_numbers)
        }
        
        # Get episode IDs for the season and selected episodes
        episodes = get_series_episodes(series_id, season_number, headers)
        
        if not episodes:
            logger.error(f"No episodes found for series {series_id} season {season_number}")
            return False
        
        # Filter to only selected episodes
        valid_episode_numbers = []
        for num in episode_numbers:
            if any(ep['episodeNumber'] == num for ep in episodes):
                valid_episode_numbers.append(num)
            else:
                logger.warning(f"Episode {num} not found in {series['title']} Season {season_number}")
        
        if not valid_episode_numbers:
            logger.error(f"No valid episodes found for selection {episode_numbers}")
            return False
        
        # Monitor selected episodes
        monitor_success = monitor_specific_episodes(
            series_id, 
            season_number, 
            valid_episode_numbers, 
            headers
        )
        
        if not monitor_success:
            logger.error(f"Failed to monitor episodes for series {series_id}")
            return False
        
        # Get episode IDs for searching
        episode_ids = [
            ep['id'] for ep in episodes 
            if ep['episodeNumber'] in valid_episode_numbers
        ]
        
        if not episode_ids:
            logger.error(f"Failed to find episode IDs for {valid_episode_numbers}")
            return False
        
        # Trigger search for the episodes
        search_success = search_episodes(series_id, episode_ids, headers)
        
        if search_success:
            logger.info(f"Successfully set up monitoring and search for {len(valid_episode_numbers)} episodes")
            return True
        else:
            logger.error(f"Failed to search for episodes")
            return False
            
    except Exception as e:
        logger.error(f"Error processing episode selection: {str(e)}", exc_info=True)
        return False

# Add this new function to your episeerr_utils.py file:

def process_episode_selection_with_season(series_id, season_number, episode_numbers):
    """
    Process episode selection with explicit season number - ENHANCED VERSION
    
    :param series_id: Sonarr series ID
    :param season_number: Explicit season number
    :param episode_numbers: List of episode numbers to monitor
    :return: True if successful, False otherwise
    """
    try:
        series_id = int(series_id)
        season_number = int(season_number)
        headers = get_sonarr_headers()
        
        logger.info(f"Processing episode selection for series {series_id}, season {season_number}, episodes {episode_numbers}")
        
        # Get series info
        series_response = http.get(
            f"{SONARR_URL}/api/v3/series/{series_id}",
            headers=headers
        )
        
        if not series_response.ok:
            logger.error(f"Failed to get series. Status: {series_response.status_code}")
            return False
            
        series = series_response.json()
        logger.info(f"Processing episodes for {series['title']} Season {season_number}: {episode_numbers}")
        
        # Store in pending_selections for processing
        pending_selections[str(series_id)] = {
            'title': series['title'],
            'season': season_number,
            'episodes': [],
            'selected_episodes': set(episode_numbers)
        }
        
        # Get episode IDs for the season and selected episodes
        episodes = get_series_episodes(series_id, season_number, headers)
        
        if not episodes:
            logger.error(f"No episodes found for series {series_id} season {season_number}")
            return False
        
        # Filter to only selected episodes and log details
        valid_episode_numbers = []
        episode_ids_to_monitor = []
        
        for num in episode_numbers:
            matching_episode = next((ep for ep in episodes if ep['episodeNumber'] == num), None)
            if matching_episode:
                valid_episode_numbers.append(num)
                episode_ids_to_monitor.append(matching_episode['id'])
                logger.info(f"Found episode {num}: ID {matching_episode['id']} - {matching_episode.get('title', 'Unknown')}")
            else:
                logger.warning(f"Episode {num} not found in {series['title']} Season {season_number}")
        
        if not valid_episode_numbers:
            logger.error(f"No valid episodes found for selection {episode_numbers}")
            return False
        
        logger.info(f"Monitoring episodes: {valid_episode_numbers} (IDs: {episode_ids_to_monitor})")
        
        # Monitor selected episodes
        monitor_response = http.put(
            f"{SONARR_URL}/api/v3/episode/monitor",
            headers=headers,
            json={"episodeIds": episode_ids_to_monitor, "monitored": True}
        )
        
        if not monitor_response.ok:
            logger.error(f"Failed to monitor episodes. Status: {monitor_response.status_code}")
            logger.error(f"Response: {monitor_response.text}")
            return False
        
        logger.info(f"Successfully monitored {len(episode_ids_to_monitor)} episodes")
        
        # Trigger search for the episodes
        search_payload = {
            "name": "EpisodeSearch",
            "episodeIds": episode_ids_to_monitor
        }
        
        search_response = http.post(
            f"{SONARR_URL}/api/v3/command",
            headers=headers,
            json=search_payload
        )
        
        if search_response.ok:
            logger.info(f"Successfully triggered search for {len(episode_ids_to_monitor)} episodes")
            return True
        else:
            logger.error(f"Failed to search for episodes. Status: {search_response.status_code}")
            logger.error(f"Search response: {search_response.text}")
            return False
            
    except Exception as e:
        logger.error(f"Error processing episode selection: {str(e)}", exc_info=True)
        return False


def check_and_cancel_unmonitored_downloads():
    """
    Enhanced version with better episode selection awareness
    """
    headers = get_sonarr_headers()
    
    logger.info("Starting unmonitored download cancellation check")
    logger.info(f"Episodes tag ID: {EPISEERR_DEFAULT_TAG_ID}")
    
    try:
        # Retrieve current queue
        queue_response = http.get(f"{SONARR_URL}/api/v3/queue", headers=headers)
        
        if not queue_response.ok:
            logger.error(f"Failed to retrieve queue. Status: {queue_response.status_code}")
            return
        
        queue = queue_response.json().get('records', [])
        logger.info(f"Total queue items: {len(queue)}")
        
        if len(queue) == 0:
            logger.info("No items in queue to process")
            return
            
        # Track cancelled items
        cancelled_count = 0
        
        for item in queue:
            # Detailed logging for each queue item
            logger.info(f"Examining queue item: {item.get('title', 'Unknown')}")
            logger.info(f"Series ID: {item.get('seriesId')}, Episode ID: {item.get('episodeId')}")
            
            # Check if this is a TV episode
            if item.get('seriesId') and item.get('episodeId'):
                # Get series details to check for episeerr tags
                series_response = http.get(
                    f"{SONARR_URL}/api/v3/series/{item['seriesId']}", 
                    headers=headers
                )
                
                if not series_response.ok:
                    logger.error(f"Failed to get series details for ID {item['seriesId']}")
                    continue
                
                series = series_response.json()
                
                # Log series tags
                logger.info(f"Series tags: {series.get('tags', [])}")
                
                # Check if series has episeerr tags
                has_episeerr_tag = (
                    EPISEERR_DEFAULT_TAG_ID in series.get('tags', []) or
                    EPISEERR_SELECT_TAG_ID in series.get('tags', [])
                )
                
                if has_episeerr_tag:
                    # Get episode details
                    episode_info = get_episode_info(item['episodeId'], headers)
                    
                    if episode_info:
                        episode_number = episode_info.get('episodeNumber')
                        season_number = episode_info.get('seasonNumber')
                        logger.info(f"Episode details: S{season_number}E{episode_number}, Monitored: {episode_info.get('monitored')}")
                        
                        # Check pending_selections for this series first
                        series_id_str = str(item.get('seriesId'))
                        should_cancel = False
                        
                        if series_id_str in pending_selections:
                            series_info = pending_selections[series_id_str]
                            selected_episodes = series_info.get('selected_episodes', set())
                            selection_season = series_info.get('season')
                            
                            # If this episode is not in selected episodes for the selected season, cancel it
                            if season_number == selection_season and episode_number not in selected_episodes:
                                logger.info(f"Episode S{season_number}E{episode_number} not in selected episodes {selected_episodes}. Cancelling download.")
                                should_cancel = True
                            elif season_number != selection_season:
                                logger.info(f"Episode is from season {season_number}, but selection is for season {selection_season}. Cancelling download.")
                                should_cancel = True
                        
                        # If not in pending_selections, check monitored status
                        elif not episode_info.get('monitored', False):
                            logger.info(f"Episode S{season_number}E{episode_number} is unmonitored. Cancelling download.")
                            should_cancel = True
                        
                        if should_cancel:
                            cancel_success = cancel_download(item['id'], headers)
                            
                            if cancel_success:
                                series_title = series.get('title', 'Unknown Series')
                                logger.info(
                                    f"Cancelled download for episeerr series: "
                                    f"{series_title} - S{season_number}E{episode_number}"
                                )
                                cancelled_count += 1
                            else:
                                logger.error(f"Failed to cancel download for {series.get('title')} - Episode ID {item['episodeId']}")
                        else:
                            logger.info(f"Episode S{season_number}E{episode_number} is monitored/selected - keeping download")
                    else:
                        logger.warning(f"Could not get episode info for ID {item['episodeId']}")
                else:
                    logger.debug(f"Series {series.get('title')} already processed (no control tags) - skipping download queue check")
        
        # Log summary
        logger.info(f"Cancellation check complete. Cancelled {cancelled_count} unmonitored downloads for episeerr series")
    
    except requests.exceptions.ConnectionError:
        logger.warning("Error in download queue monitoring: Sonarr not reachable")
    except Exception as e:
        logger.error(f"Error in download queue monitoring: {str(e)}", exc_info=True)

def save_request(series_id, title, season, episodes, request_id=None):
    """
    Save a request for episode selection to the requests directory.
    
    :param series_id: Sonarr series ID
    :param title: Series title
    :param season: Season number
    :param episodes: List of episode dictionaries
    :param request_id: Optional Jellyseerr request ID
    :return: Request ID string
    """
    try:
        # Create simplified episode list for display
        episode_list = [
            {
                'episodeNumber': ep.get('episodeNumber'),
                'title': ep.get('title', 'Unknown'),
                'id': ep.get('id')
            }
            for ep in episodes
        ]
        
        # Create request entry
        request_entry = {
            'id': f"{series_id}_{season}_{int(time.time())}",
            'series_id': series_id,
            'title': title,
            'season': season,
            'episodes': episode_list,
            'request_id': request_id,
            'selected_episodes': [],
            'created_at': int(time.time())
        }
        
        # Ensure the requests directory exists
        os.makedirs(REQUESTS_DIR, exist_ok=True)
        
        # Save request entry
        filename = f"{request_entry['id']}.json"
        with open(os.path.join(REQUESTS_DIR, filename), 'w') as f:
            json.dump(request_entry, f, indent=2)
        
        logger.info(f"Created request entry for {title} Season {season}")
        
        return request_entry['id']
        
    except Exception as e:
        logger.error(f"Error saving request: {str(e)}", exc_info=True)
        return None

# Initialize tags on import
#create_episeerr_default_tag()
#create_episeerr_select_tag()