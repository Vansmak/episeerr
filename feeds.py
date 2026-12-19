"""
Episeerr Feeds - private ICS/RSS links scoped to shows a user actually
follows (has a rule assigned), not everything Sonarr monitors. Each feed is
a row in settings_db's `feeds` table with a random token; the feed link
itself is unauthenticated (same LAN-trust tier as Episeerr's other webhook
routes) - the token is the access control.

Event types (v1): airing (Sonarr calendar, tagged premiere/finale), ready
(recent downloads), leaving_soon (grace/dormant cleanup heads-up, via
media_processor._scan_grace_preview).
"""

import os
import json
import time
from datetime import datetime, timedelta
from xml.sax.saxutils import escape as xml_escape

import requests
from flask import Blueprint, render_template, request, jsonify, Response, abort

from logging_config import main_logger as logger
import settings_db

feeds_bp = Blueprint('feeds', __name__)


def _get_sonarr_config():
    from episeerr_utils import normalize_url
    service = settings_db.get_service('sonarr', 'default')
    if service:
        return normalize_url(service['url']), service['api_key']
    return os.getenv('SONARR_URL'), os.getenv('SONARR_API_KEY')


def fetch_sonarr_calendar(start, end):
    """GET Sonarr's calendar for [start, end] (datetime objects). Shared by
    dashboard.py's calendar widget and Feeds so the request isn't built
    twice."""
    sonarr_url, sonarr_api_key = _get_sonarr_config()
    if not sonarr_url or not sonarr_api_key:
        return []
    headers = {'X-Api-Key': sonarr_api_key}
    params = {
        'start': start.strftime('%Y-%m-%d'),
        'end': end.strftime('%Y-%m-%d'),
        'includeSeries': 'true',
        'includeUnmonitored': 'false',
    }
    try:
        response = requests.get(f"{sonarr_url}/api/v3/calendar", headers=headers, params=params, timeout=10)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        logger.error(f"[Feeds] Sonarr calendar fetch failed: {e}")
        return []


def _fetch_series_episodes(sonarr_url, sonarr_api_key, series_id):
    try:
        headers = {'X-Api-Key': sonarr_api_key}
        response = requests.get(f"{sonarr_url}/api/v3/episode", headers=headers,
                                 params={'seriesId': series_id}, timeout=10)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        logger.error(f"[Feeds] Sonarr episode fetch failed for series {series_id}: {e}")
        return []


def _resolve_scope(feed, config):
    """Return the series_ids this feed should cover, per event type.

    Recency only makes sense for 'ready': a just-finished download already
    implies recent activity, so filtering adds little. 'airing' and
    'leaving_soon' deliberately ignore recency even under active_recent -
    a show on a long hiatus before its new season is exactly the case a
    recency filter would wrongly hide, and 'leaving_soon' only ever fires
    for shows that have already gone stale, so recency-filtering it would
    hide the warning right when it matters most.
    """
    series_rules = {}
    for rule_name, rule in config.get('rules', {}).items():
        for series_id_str in rule.get('series', {}).keys():
            series_rules[int(series_id_str)] = rule_name

    scope_mode = feed.get('scope_mode', 'active_recent')

    if scope_mode == 'rule':
        wanted_rules = set(feed.get('scope_rule_names') or [])
        rule_scoped = {sid for sid, rule_name in series_rules.items() if rule_name in wanted_rules}
        return {'airing': rule_scoped, 'ready': rule_scoped, 'leaving_soon': rule_scoped}

    if scope_mode == 'all':
        all_scoped = set(series_rules.keys())
        return {'airing': all_scoped, 'ready': all_scoped, 'leaving_soon': all_scoped}

    # active_recent (default)
    all_ruled = set(series_rules.keys())
    recency_days = feed.get('recency_days') or 30
    cutoff = time.time() - (recency_days * 86400)
    recent = set()
    for sid, rule_name in series_rules.items():
        rule = config['rules'].get(rule_name, {})
        series_data = rule.get('series', {}).get(str(sid))
        activity_date = series_data.get('activity_date') if isinstance(series_data, dict) else None
        if activity_date and activity_date >= cutoff:
            recent.add(sid)
    return {'airing': all_ruled, 'ready': recent, 'leaving_soon': all_ruled}


def _airing_events(feed, scoped_series_ids):
    sonarr_url, sonarr_api_key = _get_sonarr_config()
    lookahead_days = feed.get('lookahead_days') or 14
    now = datetime.now()
    calendar = fetch_sonarr_calendar(now, now + timedelta(days=lookahead_days))

    episodes_cache = {}  # series_id -> full episode list, fetched once per series
    events = []
    for ep in calendar:
        series_id = ep.get('seriesId')
        if series_id not in scoped_series_ids:
            continue

        air_date_str = ep.get('airDateUtc', '')
        try:
            # Sonarr gives UTC; drop tzinfo so this sorts against the naive
            # datetime.now()-based dates from ready/leaving_soon events
            # instead of raising on offset-naive vs offset-aware compare.
            air_date = datetime.fromisoformat(air_date_str.replace('Z', '+00:00')).replace(tzinfo=None)
        except Exception:
            continue

        episode_number = ep.get('episodeNumber')
        season_number = ep.get('seasonNumber')
        is_premiere = episode_number == 1

        is_finale = False
        if series_id not in episodes_cache:
            episodes_cache[series_id] = _fetch_series_episodes(sonarr_url, sonarr_api_key, series_id)
        season_eps = [e for e in episodes_cache[series_id] if e.get('seasonNumber') == season_number]
        if season_eps:
            last_ep_num = max(e.get('episodeNumber', 0) for e in season_eps)
            is_finale = episode_number == last_ep_num

        series_title = ep.get('series', {}).get('title', 'Unknown')
        events.append({
            'type': 'airing',
            'series_title': series_title,
            'episode_title': ep.get('title', 'TBA'),
            'season': season_number,
            'episode': episode_number,
            'date': air_date,
            'is_premiere': is_premiere,
            'is_finale': is_finale,
            'summary': f"{series_title} S{season_number:02d}E{episode_number:02d} airs"
                       + (" (season premiere)" if is_premiere else " (season finale)" if is_finale else ""),
        })
    return events


def _ready_events(feed, scoped_series_ids):
    downloads_file = os.path.join(os.getcwd(), 'data', 'recent_downloads.json')
    if not os.path.exists(downloads_file):
        return []
    try:
        with open(downloads_file, 'r') as f:
            downloads = json.load(f)
    except Exception:
        return []

    events = []
    for dl in downloads:
        if dl.get('series_id') not in scoped_series_ids:
            continue
        try:
            dt = datetime.fromisoformat(dl['timestamp'])
        except Exception:
            continue
        events.append({
            'type': 'ready',
            'series_title': dl.get('series_title', 'Unknown'),
            'episode_title': dl.get('episode_title', ''),
            'season': dl.get('season'),
            'episode': dl.get('episode'),
            'date': dt,
            'summary': f"{dl.get('series_title', 'Unknown')} S{dl.get('season', 0):02d}E{dl.get('episode', 0):02d} ready to watch",
        })
    return events


def _leaving_soon_events(feed, config, scoped_series_ids):
    import media_processor
    _, full_series_lookup = media_processor._fetch_sonarr_series_lookup()
    series_lookup = {sid: info for sid, info in full_series_lookup.items() if sid in scoped_series_ids}
    previews = media_processor._scan_grace_preview(config, series_lookup, time.time())

    leaving_soon_days = feed.get('leaving_soon_days') or 3
    best_per_series = {}
    for p in previews:
        if p['series_id'] not in scoped_series_ids:
            continue
        if p['days_remaining'] > leaving_soon_days:
            continue
        existing = best_per_series.get(p['series_id'])
        if existing is None or p['days_remaining'] < existing['days_remaining']:
            best_per_series[p['series_id']] = p

    events = []
    now = datetime.now()
    for p in best_per_series.values():
        days_remaining = p['days_remaining']
        if days_remaining <= 0:
            summary = f"{p['series_title']}: eligible for cleanup now ({p['day_field']})"
        else:
            summary = f"{p['series_title']}: leaves in {round(days_remaining)} day(s) ({p['day_field']})"
        events.append({
            'type': 'leaving_soon',
            'series_title': p['series_title'],
            'date': now + timedelta(days=max(days_remaining, 0)),
            'summary': summary,
        })
    return events


def compute_feed_events(feed):
    """Build the full, sorted event list for one feed row."""
    from episeerr import load_config
    config = load_config()
    scope = _resolve_scope(feed, config)

    event_types = feed.get('event_types') or []
    events = []
    if 'airing' in event_types:
        events += _airing_events(feed, scope['airing'])
    if 'ready' in event_types:
        events += _ready_events(feed, scope['ready'])
    if 'leaving_soon' in event_types:
        events += _leaving_soon_events(feed, config, scope['leaving_soon'])

    events.sort(key=lambda e: e['date'])
    return events


def render_ics(events, feed_name):
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//Episeerr//Feeds//EN',
        f'X-WR-CALNAME:{feed_name}',
    ]
    for i, ev in enumerate(events):
        dt = ev['date'].strftime('%Y%m%dT%H%M%S')
        uid = f"episeerr-{ev['type']}-{i}-{dt}@episeerr"
        lines += [
            'BEGIN:VEVENT',
            f'UID:{uid}',
            f'DTSTAMP:{datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")}',
            f'DTSTART:{dt}',
            f'SUMMARY:{_ics_escape(ev["summary"])}',
            'END:VEVENT',
        ]
    lines.append('END:VCALENDAR')
    return '\r\n'.join(lines) + '\r\n'


def _ics_escape(text):
    return text.replace('\\', '\\\\').replace(',', '\\,').replace(';', '\\;').replace('\n', '\\n')


def render_rss(events, feed_name, base_url):
    items = []
    for ev in events:
        pub_date = ev['date'].strftime('%a, %d %b %Y %H:%M:%S +0000')
        items.append(f"""    <item>
      <title>{xml_escape(ev['summary'])}</title>
      <description>{xml_escape(ev['summary'])}</description>
      <pubDate>{pub_date}</pubDate>
      <guid isPermaLink="false">{xml_escape(ev['type'])}-{xml_escape(ev['summary'])}-{pub_date}</guid>
    </item>""")

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>{xml_escape(feed_name)}</title>
    <link>{xml_escape(base_url)}</link>
    <description>Episeerr feed: {xml_escape(feed_name)}</description>
{chr(10).join(items)}
  </channel>
</rss>
"""


# ============================================================================
# ROUTES
# ============================================================================

@feeds_bp.route('/feeds')
def feeds_page():
    feeds = settings_db.list_feeds()
    from episeerr import load_config
    rule_names = list(load_config().get('rules', {}).keys())
    return render_template('feeds.html', feeds=feeds, rule_names=rule_names)


@feeds_bp.route('/api/feeds', methods=['POST'])
def create_feed():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'Name is required'}), 400
    token = settings_db.save_feed(
        name=name,
        event_types=data.get('event_types') or ['airing', 'ready'],
        scope_mode=data.get('scope_mode', 'active_recent'),
        scope_rule_names=data.get('scope_rule_names'),
        recency_days=int(data.get('recency_days') or 30),
        lookahead_days=int(data.get('lookahead_days') or 14),
        leaving_soon_days=int(data.get('leaving_soon_days') or 3),
    )
    return jsonify({'success': True, 'token': token})


@feeds_bp.route('/api/feeds/<int:feed_id>', methods=['PATCH'])
def update_feed_route(feed_id):
    data = request.get_json(silent=True) or {}
    existing = settings_db.get_feed_by_id(feed_id)
    if not existing:
        return jsonify({'success': False, 'error': 'Feed not found'}), 404
    settings_db.update_feed(
        feed_id,
        name=(data.get('name') or existing['name']).strip(),
        event_types=data.get('event_types', existing['event_types']),
        scope_mode=data.get('scope_mode', existing['scope_mode']),
        scope_rule_names=data.get('scope_rule_names', existing['scope_rule_names']),
        recency_days=int(data.get('recency_days', existing['recency_days'])),
        lookahead_days=int(data.get('lookahead_days', existing['lookahead_days'])),
        leaving_soon_days=int(data.get('leaving_soon_days', existing['leaving_soon_days'])),
    )
    return jsonify({'success': True})


@feeds_bp.route('/api/feeds/<int:feed_id>', methods=['DELETE'])
def delete_feed_route(feed_id):
    settings_db.delete_feed(feed_id)
    return jsonify({'success': True})


@feeds_bp.route('/feed/<token>.ics')
def feed_ics(token):
    feed = settings_db.get_feed_by_token(token)
    if not feed:
        abort(404)
    settings_db.touch_feed_accessed(token)
    events = compute_feed_events(feed)
    body = render_ics(events, feed['name'])
    return Response(body, mimetype='text/calendar')


@feeds_bp.route('/feed/<token>.rss')
def feed_rss(token):
    feed = settings_db.get_feed_by_token(token)
    if not feed:
        abort(404)
    settings_db.touch_feed_accessed(token)
    events = compute_feed_events(feed)
    body = render_rss(events, feed['name'], request.url_root)
    return Response(body, mimetype='application/rss+xml')
