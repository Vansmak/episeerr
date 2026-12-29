# Changelog

## v4.2.3-dev

### ✨ New

- **Movie collections: opt-in "grab next on watch"** (`collection_mode` movie-rule flag) — movie rules were purely a cleanup engine with no way to follow a franchise forward. A new checkbox on any movie rule, unchecked by default: when a movie assigned to that rule is watched, Episeerr looks up its TMDB collection and automatically adds/monitors/searches the next movie in it by release year, one at a time, tagged under the same rule so the chain continues and the rule's existing grace/dormant cleanup settings apply to it too. Different franchises can use different rules with different cleanup policies (e.g. a "keep everything" rule for one series, "delete after watched" for another). Only ever acts forward from a movie you've explicitly assigned to a collection-mode rule — anything else already in the library (e.g. a prequel you grabbed separately, out of sequence) is never touched, since it was never assigned to the rule. (`movie_processor.py`, `episeerr.py`, `templates/movie_rules.html`)

## v4.2.2

### ✨ New

- **Sync existing episodes to a rule now, opt-in** (episeerr#124) — assigning or reassigning a rule to an existing series only ever changed what happens going forward (same as `always_have`'s existing add-only behavior); it never touched an already-downloaded library on its own, even moving a 10-episode season you've never watched onto a "keep 1 + get 2 ahead" rule. The best way to avoid that in the first place is still tagging the series `episeerr_<rulename>` at request time (or enabling `auto_assign_new_series`) so Episeerr's monitoring decision happens before anything downloads - this doesn't change that. For the after-the-fact case, the Library/select page's rule-assignment controls (bulk bar and the per-show drawer) gained a new opt-in checkbox, unchecked by default: "Sync existing episodes to rule now." Checking it makes that series' monitoring match the rule's keep/get window immediately - anything the get-ahead window is missing gets monitored (and searched, if the rule's `action_option` is `search`), and anything already downloaded outside that window is queued to Pending Deletions for review, never deleted directly. Left unchecked, today's behavior is completely unchanged.

### 🐛 Fixes

- **SeriesAdd started the rule at S1E1 even for a show added with only future episodes monitored** — e.g. adding a show for an upcoming new season after already watching everything live years ago (no Episeerr tracking at the time) grabbed S1E1 instead of picking up where the viewer actually was. Now respects Sonarr's own "future episodes" monitor choice: the series is tracked as watched through the latest aired episode, only the unaired episodes Sonarr already chose stay monitored, nothing is searched, and the next season's premiere is caught by `reconcile_future_seasons`. (`episeerr_utils.py`, `webhooks.py`)

(`media_processor.py`, `episeerr.py`, `episeerr_utils.py`, `webhooks.py`, `templates/rules_index.html`)

## v4.2.1

### 🔒 Security

- **The v4.1.2 art-proxy fix didn't fully close the Jellyfin API key exposure it described** — that fix correctly scoped which hosts could be *fetched* at all (blocking SSRF to private/internal IPs), but never scoped which hosts the auth headers themselves were *sent to*. A public, caller-supplied URL — directly, or via a redirect off a legitimate host — still received the configured Jellyfin API key regardless of `allowed_hosts`. Privately reported rather than as a public issue. Headers are now only attached when the request is actually going to a host in `allowed_hosts`, re-checked on every redirect hop; verified with an automated test covering the direct case, the redirect-off-host case, the legitimate-host case, and Emby/Plex's no-header callers. (`episeerr_utils.py`)

## v4.2.0

### ✨ New Features

- **Kodi support** (`integrations/kodi.py`, new) — sequential-mode watch detection via a persistent WebSocket connection to Kodi's own control port, reacting the instant Kodi pushes a `VideoLibrary.OnUpdate` notification (no polling at all). Catalog-mode shows (see below) query Kodi's ordinary HTTP JSON-RPC endpoint live, on demand. Verified end-to-end against a real Kodi instance during development, including a real bug fix: the push notification's own `playcount` field isn't reliably present for a natural in-player watch (only when set via the API), so the listener now always double-checks the episode's real current playcount via a follow-up call rather than trusting the notification payload directly.
- **Catalog tracking mode** (`tracking_mode: 'catalog'` rule field) — for shows watched non-sequentially (e.g. SNL), where there's no single "furthest episode reached" position for grace/keep to anchor to. Instead of a durable bookmark, a new periodic cleanup pass live-queries the configured media server for each episode's actual watched status every cycle - no new storage, so a missed webhook can't leave anything stuck, and an episode marked watched directly in the player's own UI is picked up too. `always_have` permanent-protection ranges (e.g. `s1-49`) apply exactly as before, no changes needed there. `keep_type`/`keep_count` don't apply in this mode.

### 🐛 Bug Fixes

- **Shared multi-episode-file protection** — if two Sonarr episodes point at the same file (a season-pack import, a native double-episode release, or anything added outside episeerr's own get-logic), episeerr no longer deletes that file while a sibling episode referencing it still isn't eligible. Applies to every deletion path (Keep rule, Grace/Dormant cleanup, and manual Pending Deletions approval) via one shared helper. Surfaced explicitly in the approve-deletions response and the Pending Deletions page, not just the logs, so an "approved but nothing happened" case isn't silently confusing. Pending Deletions entries now also show each episode's stored file path for verification.

(`media_processor.py`, `pending_deletions.py`, `episeerr.py`, `integrations/kodi.py`, `templates/edit_rule.html`, `templates/create_rule.html`, `templates/pending_deletions.html`, `requirements.txt`)

## v4.1.7

### 🐛 Bug Fixes

- **v4.1.6 container wouldn't start at all (#123)** — `feeds.py` is imported at module load (`from feeds import feeds_bp`), but the Dockerfile copies app files by an explicit named list and `feeds.py`/`backup.py` were never added to it when Feeds/Backup shipped, so every worker crashed with `ModuleNotFoundError: No module named 'feeds'` on boot. Added both to the Dockerfile's COPY list. (`Dockerfile`)

## v4.1.6

### ✨ New Features

- **Feeds** — a new `/feeds` page to build private calendar (ICS) or RSS links scoped to shows you're actually tracking, not everything Sonarr monitors. Pick from airing (tagged premiere/finale), downloaded/ready-to-watch, and leaving-soon (grace/dormant preview) events, scoped to all ruled shows, specific rules, or just actively-watched ones. The public `/feed/<token>.ics` and `.rss` links are token-authed; the management page and CRUD API stay behind normal session auth like everything else.
- **Backup & Restore** — a new card on the Scheduler/Admin page to export a zip of `config/` + `data/` on demand, with a daily automatic backup (keeps the last 7) riding the existing scheduler loop, and a restore-from-upload path with zip-slip protection.

### 🐛 Bug Fixes

- **Blank Poll Interval / Trigger % crashed Jellyfin and Emby watch processing (#121)** — the setup form never actually displayed these fields' default values when nothing had been saved yet (every other field type did), so the box looked blank and an unrelated resave of that integration's settings would persist an empty string. `config.get(key, default)` only falls back when a key is *missing*, not when it's present-but-blank, so `int('')`/`float('')` then crashed on the next webhook or poll. Fixed at three layers: the form now shows the real default, both fields are required, and every read site (plus the save path) tolerates a blank regardless of how it got there. Same bug existed in Emby's copy of this code and is fixed there too.
- **Jellyfin webhook 400s were invisible in Episeerr's own logs (#122)** — the handler used `request.json`, which raises its own opaque 400 *before* any of our code runs if the body isn't valid JSON, so a misconfigured webhook (most commonly: "Send All Properties (ignores template)" left unchecked in Jellyfin's webhook plugin) only ever showed up in Jellyfin's own log, never ours. Switched to `request.get_json(silent=True)` so the raw body and an actionable message are now logged on our side too; documented the "Send All Properties" requirement in the setup help text.

## v4.1.5

### 🐛 Bug Fixes

- **Jellyfin playback detected and matched, but never processed on native/venv installs** — every watch-trigger spawned a brand new `python3 media_processor.py <tempfile>` subprocess to do the actual processing. On Docker this always worked since the image guarantees which interpreter `python3` resolves to and the working directory; on a native/venv install (e.g. launched via cron/screen without the venv activated) `python3` can resolve to the system interpreter instead, silently breaking the subprocess with no indication in the "Found match" log lines, since those happen before the subprocess is even spawned. Jellyfin's processing (`process_episode`, used by both PlaybackProgress and polling modes) now calls `media_processor`'s webhook-processing logic directly in-process instead of spawning a subprocess, removing the interpreter-resolution dependency entirely; also fixes the TVDB id resolved earlier in the same function being discarded instead of passed through to series matching. Tautulli/Emby/Plex/the legacy `/webhook` route still use the subprocess pattern (left as-is, no reports there) but now resolve the interpreter via `sys.executable` instead of a hardcoded `"python3"`, so they're no longer exposed to the same class of bug. Reported as #119, root-caused with the reporter's help. (`media_processor.py`, `integrations/jellyfin.py`, `integrations/tautulli.py`, `integrations/emby.py`, `integrations/plex.py`, `webhooks.py`)

## v4.1.4

### 🐛 Bug Fixes

- **#117 follow-up: the actual main cause of a request producing two downloads, plus a Hit-and-Run risk in v4.1.3's fix** — a reporter traced their case to Jellyseerr/Overseerr: it adds and searches Sonarr directly through its own connection, before Sonarr's `SeriesAdd` webhook even reaches episeerr, so episeerr's own initial-rule-selection search (for the same season/episodes) was a guaranteed second search, not just an occasional indexer race. Episeerr now checks what's already on disk or already queued/downloading before firing its own search, and skips it entirely when there's nothing left to grab. Separately, v4.1.3's after-the-fact duplicate-grab cleanup unconditionally cancelled every extra download, including torrents - on a private tracker, aborting a snatched-but-never-seeded torrent is a classic Hit-and-Run trigger. It now only auto-cancels usenet duplicates (no seeding requirement there) and just logs a warning for torrent duplicates instead, leaving the decision to the user. (`episeerr_utils.py`, `episeerr.py`)

## v4.1.3

### 🐛 Bug Fixes

- **Requesting a whole season could grab it twice** — a single `SeasonSearch`/`EpisodeSearch` command episeerr sends can race inside Sonarr's own decision engine: if two releases (e.g. two season packs from different indexers) both satisfy the same missing episodes, Sonarr can grab both before the first grab updates its own "no longer wanted" state. Episeerr only ever sends the one command; this was entirely Sonarr's own search/grab behavior and not something episeerr could see or prevent up front. Episeerr now reconciles ~25s after any initial-request search (new-series webhook intake and pending-request rule assignment): if more than one download in Sonarr's queue covers the same episodes, it keeps the earliest-grabbed one and cancels the rest before they finish wasting bandwidth/disk. Watch-triggered re-searches are unaffected. Reported as #117. (`episeerr_utils.py`, `episeerr.py`)

## v4.1.2

### 🔒 Security

- **The same art-proxy SSRF/reflected-content-type pattern fixed in v4.1.1 for Sonos was also present in the Emby, Jellyfin, and Plex integrations**, each with its own copy-pasted `/art?url=...` route. Emby's and Jellyfin's had no host validation at all (not even v4.1.1's weak denylist), and Jellyfin's additionally attached the configured Jellyfin API key as a request header to whatever URL was supplied — meaning a crafted link could have exfiltrated it to an attacker-controlled server. Plex's had a port-only allowlist (32400/32469/443/80), which doesn't stop SSRF to another internal service on one of those ports and did nothing for the content-type angle. Fixed by extracting a single shared, reviewed implementation (`episeerr_utils.media_art_proxy`) all four integrations now call: a private/loopback/reserved target is only allowed if it matches that integration's own configured server, `Content-Type` must start with `image/`, and `X-Content-Type-Options: nosniff` is set. (`episeerr_utils.py`, `integrations/emby.py`, `integrations/jellyfin.py`, `integrations/plex.py`)

---

## v4.1.1

### 🔒 Security

- **Sonos album-art proxy (`/api/integration/sonos/art`) was vulnerable to SSRF and reflected-content-type attacks on installs without `REQUIRE_AUTH` enabled (the default).** The route's private-IP denylist was a weak substring check that missed most RFC1918 ranges, and it echoed back whatever `Content-Type` a fetched URL returned with no `image/*` restriction, allowing a crafted URL to serve HTML that would render on Episeerr's own origin. Fixed: private/loopback/link-local targets are now only allowed when they match a real Sonos zone player on your own household (verified against its own topology discovery), responses are rejected unless `Content-Type` starts with `image/`, and `X-Content-Type-Options: nosniff` is set. Reported via responsible disclosure by Kayra Baykara (VELNAR). (`integrations/sonos.py`)

---

## v4.1.0

### ✨ New Features

- **First-load setup wizard** — new installs land on `/wizard` instead of an empty dashboard: connect Sonarr + a media server, then create your first rule, each step reusing the real Setup and Create Rule pages rather than a reimplementation, with a "skip for now" escape hatch. Stops redirecting there on its own once both are done. (`episeerr.py`, `templates/wizard.html`)
- **Configurable default start page** — a Dashboard/Library/Rules setting in Scheduler/Admin controls where `/` sends you once setup is complete, instead of always the dashboard. (`episeerr.py`, `templates/scheduler_admin.html`)
- **Pending Items moved from the sidebar onto the Dashboard** — a "Needs Attention" card (new series needing a rule, episodes pending deletion) replaces the old sidebar nav row, hidden entirely when there's nothing of either kind. A small always-visible bell in the sidebar header keeps the alert visible regardless of which page you've set as your default landing page. (`templates/base.html`, `templates/dashboard.html`)
- **Library page: per-show grace/dormant status** — e.g. "Grace (unwatched): 3/14d", from the `activity_date` the cleanup scheduler already caches, shown only while still counting down so a show that's already converged to its keep_count floor doesn't read as falsely "overdue". (`episeerr.py`)
- **Library page: rule parameter chips** — select a rule in the filter bar and see its real get/keep/grace/dormant settings without leaving the page; a rule's Description cell on the Rules page now falls back to the same chips when no description is set. (`episeerr.py`, `templates/rules.html`, `templates/rules_index.html`)
- **Library page: rule-driven episode "block" chips** — the kept episode(s) + the next fetched episode(s) (ready / upcoming-with-date / TBD / missing), using the same keep-window/get-window logic `media_processor.py` uses for real cleanup and fetching, plus `always_have`/`keep_pilot`-protected episodes shown as a distinct "pinned" state. Loaded lazily per-show after the page renders (see Performance below). Series cards also switched from portrait posters to banner art. (`episeerr.py`, `templates/rules_index.html`)
- **Library page: Grid/List toggle** — Grid stays the banner-card browsing view; List is a compact table (checkbox, Series, Current Rule, Status, sortable columns) built for bulk reassignment, with its own assign/unassign/clear bar. A rule select + Save was added to the per-show detail drawer so Grid view can still reassign one show at a time. (`templates/rules_index.html`)

### 🐛 Bug Fixes

- **Rules page no longer duplicates the series-assignment table** — it used to carry a full second copy of the Library page's bulk-reassignment table and JS stacked below the rule list (literally labeled "copied from rules_index.html" in its own comment), forcing a scroll past it to see anything else. Replaced with a link to the real one, now on the Library page's List view. (episeerr#115, `episeerr.py`, `templates/rules.html`, `templates/rules_index.html`)

### ⚡ Performance

- **Library page block chips now load lazily instead of blocking page render** — computing them synchronously for the whole library on every page load meant load time scaled with library size, bottlenecked on Sonarr's own per-show response time, not just CPU. Moved to `POST /api/series-blocks`, called by the frontend only for whichever series are actually in view - page load time no longer depends on library size at all (0.6-2s → ~0.15-0.4s in testing); chips fill in moments later. (episeerr#115, `episeerr.py`, `templates/rules_index.html`)

## v4.0.17

### ✨ New Features

- **Rules page now shows each rule's most recent Get/download action** — "Got S2E6 for Stick · 2h ago" shown inline per rule, reusing the existing series→rule mapping and `searches.json` activity log (no new storage). First step toward Rules being the visible, living showcase of what Episeerr actually does, rather than a dry management table. Scoped to Gets only for now. (`activity_storage.py`, `episeerr.py`, `templates/rules.html`)

## v4.0.16

### 🐛 Bug Fixes

- **Docker sidebar logged an ERROR on every page load when the Docker integration was never configured** — `DockerIntegration._get_full_config()` always fell back to the default local socket path even when `get_service('docker')` returned nothing at all, so `/api/docker/media-containers` (called unconditionally by `base.html` on every page) tried to hit a socket that was never mounted, logging `Docker list error: [Errno 2] No such file or directory` every time and tripping log-based alerting (Dozzle, Loki, etc.) on installs that never touched the integration. Now only assumes the default socket when the service has actually been saved/enabled. (episeerr#116, `integrations/docker.py`)

## v4.0.15

### 🐛 Bug Fixes

- **Rule rename was a bare tag icon next to Edit/Delete on the Rules table, popping a browser `prompt()`** — out of place next to the icon it used, and easy to overlook as a rename control at all. Moved into Edit Rule itself: a pencil-icon toggle next to the rule name reveals an inline field + Save/Cancel, submitting to the same `/rename-rule/<name>` route. No backend change - `_rename_rule()`'s tag-sync/series-reassignment logic is untouched. (episeerr#115, `templates/edit_rule.html`, `templates/rules.html`)

## v4.0.14

### 🐛 Bug Fixes

- **Auto-assign new series silently did nothing if the Sonarr SeriesAdd webhook never reached Episeerr** (not configured, "On Series Add" unticked, wrong URL, Episeerr down at add time) — the live webhook was the only path that ever applied it. New `reconcile.check_unassigned_new_series()` sweep, run at startup and every scheduler tick: any untagged, untracked Sonarr series added after auto-assign was turned on gets assigned to the default rule (full initial selection if added within the last 24h, otherwise just tracked — an old show someone's already watching doesn't get its monitoring reset). (episeerr#110, `reconcile.py`)
- **That same sweep could misfire if Sonarr's tag list failed to fetch on a given tick** — a transient `/api/v3/tag` error returned an empty tag mapping indistinguishable from "this series genuinely has no tags," so an already-tagged series (e.g. `episeerr_select`, awaiting a manual rule choice, or a real rule tag not yet reflected in config) could get its downloads cancelled and reassigned to the default rule based on nothing but a flaky API call. The tag fetch now raises on failure like the series-list fetch beside it, aborting that tick entirely instead of guessing. (episeerr#110, `reconcile.py`)
- **Pending Deletions entries queued while dry-run was on never cleared** — turning dry-run off didn't process them, and a later live delete of the same episode didn't remove the queue entry either, so the list just grew forever and looked like deletion wasn't working. Live deletes now drop matching queue entries, each cleanup run prunes entries whose file is gone or was replaced, and the page explains in live mode that anything still listed was queued earlier and needs approve/reject. (episeerr#106, `pending_deletions.py`, `episeerr.py`, `templates/pending_deletions.html`)
- **Deleted log files stayed empty until restart** — file handlers kept writing to the open (deleted) file descriptor, invisible at its old path. New `log_handlers.py` reopens the file (recreating the `logs` folder if needed) once the path no longer matches what's open. (episeerr#111, `log_handlers.py`, `logging_config.py`, `Dockerfile`)
- **A `TMDB_API_KEY` saved in Settings after startup was ignored until restart** — it was only ever read once at import, so every TMDB-backed feature (including Pending Season/Episode Selections) kept failing against a stale or missing key. Now re-read from the settings DB, throttled to once per 10s. Pending-requests failures also now surface the real exception/HTTP status instead of a bare "Unknown error". (episeerr#73, `media_processor.py`, `episeerr.py`)

## v4.0.13

### 🐛 Bug Fixes

- **Jellyfin polling mode's recommended webhook setting never reliably started polling** — README told users to enable "Session Start" + "Playback Stop", but Jellyfin only fires `SessionStart` once per client connection, not per episode, so watching a second episode back-to-back in the same Jellyfin session/app instance never re-triggered polling. The code already handled `PlaybackStart` identically to `SessionStart` (no behavior difference), so this was a docs-only fix: now recommends "Playback Start" + "Playback Stop", matching what `templates/documentation.html` already said. (episeerr#113, `README.md`)
- **Default Jellyfin poll interval (900s/15min) could silently skip short episodes entirely under autoplay** — `poll_session()` bails out without ever processing the original episode the moment it sees the episode has changed (i.e. autoplay advanced), with no catch-up. Any episode shorter than ~30 minutes played with autoplay on risked finishing and advancing before a 15-minute poll ever got a chance to see it cross the 50% trigger. Lowered the default to 120s/2min, comfortably inside that window for virtually any episode length. (episeerr#113, `integrations/jellyfin.py`, `README.md`)

## v4.0.12

### 📝 Documentation

- **"Prefetch next season" was only documented inside an unrelated "Season Binger" example**, far from where GET/KEEP are actually explained in "Create Your First Rule" — nobody would find it there. Moved it there and added the missing explanation of GET's three types (Episodes/Seasons/All) themselves, which weren't spelled out anywhere. (`README.md`)
- Fixed a dead README table-of-contents link (`#add-series-four-ways` → the actual anchor is `#adding-series`).
- Documented the `CLEANUP_DRY_RUN` env var — live code wired into the Safety Status UI in v4.0.10, but never mentioned in README.md or the in-app Documentation page. Added as a third dry-run level alongside Global and Per-Rule in both. (`README.md`, `templates/documentation.html`)

## v4.0.11

### 🐛 Bug Fixes

- **Create Rule and Edit Rule's own JavaScript has never actually run, on any browser, ever** — both templates (plus Cleanup Logs and Dry Run Settings) put their page-specific `<script>` in a `{% block scripts %}`, but `base.html` only defines a matching placeholder for `{% block extra_js %}` — Jinja silently discards any child-template block with no matching parent block, so none of this content was ever inserted into the rendered page at all. In practice: the "Get N episode(s)/season(s)" explanation text under Get/Keep never updated, the Count field never hid itself for "All", tooltips never initialized, and the new "Prefetch next season" field added in v4.0.8 could never reveal itself when Seasons was selected — all silently dead code, not something that broke with any of today's other changes. Renamed all four to `{% block extra_js %}` to match what `base.html` actually serves. Caught chasing down why the prefetch field wasn't appearing on a real device after multiple live rebuilds ruled out every server-side explanation. (`templates/create_rule.html`, `templates/edit_rule.html`, `templates/cleanup_logs.html`, `templates/dry_run_settings.html`)

- Also hardened the Bootstrap tooltip initialization on five pages (including the two above) to fail gracefully in its own try/catch instead of being able to take the rest of a page's init down with it if the Bootstrap CDN script ever fails to load (ad-blocker, offline, network filtering) — not the root cause of the above, but a reasonable defense found along the way. (`templates/create_rule.html`, `templates/edit_rule.html`, `templates/scheduler_admin.html`, `templates/documentation.html`, `templates/view_logs.html`)

## v4.0.10

### 🐛 Bug Fixes

- **Submitting `0` for Get Count or Keep Count silently saved `1` instead** — `_normalize_rule_payload()` computed both as `_int_or_none(data.get(...)) or 1`, and Python treats `0` as falsy, so an explicit 0 (meant as "don't get anything" / "keep nothing", per the form's own hint text) was indistinguishable from a blank field and always fell back to 1. New `_int_or_default()` only falls back when the field is genuinely blank, not when it's `0`. A quick-search result's rule subtitle had the same bug showing "Keep all" for a real 0. Caught by a user question about what Keep 0 actually does - verified live via the real create-rule API that both fields now persist 0 correctly.

- **Even when `keep_count=0` for a `seasons`-type rule did get stored (e.g. hand-edited into config.json, or a legacy rule from before the above fix), it still behaved like Keep 1** — `find_episodes_leaving_keep_block()`'s seasons branch had the identical falsy-zero bug one level down (`keep_count if keep_count else 1`), so the current season was kept regardless of what was actually configured. Now correctly deletes the entire current season immediately too when Keep is 0, matching the "episodes" branch (which was already correct - its own equivalent variable was actually dead code, the real calculation already used the raw value directly). (`media_processor.py`, `episeerr.py`)

- **A `get_count=0` rule reaching Sonarr via the direct `SeriesAdd` webhook path would still fetch 1 season/episode** — `apply_initial_rule_selection()` (the webhook-add path, as opposed to the Pending-Request path fixed in #105) had the identical `get_count or 1` bug, dormant until just now since 0 could never actually be saved before the fix above made it reachable. Caught by auditing every `get_count`/`keep_count` fallback in the codebase specifically because this release changes which values can now actually reach them. (`episeerr_utils.py`)

## v4.0.9

### ✨ New Features

- **Update-available indicator** — the version number in the sidebar now checks GitHub's latest stable release in the background and shows a small "Update" badge (linking straight to the release page) when a newer version exists. Checked once per page load; the backend caches the GitHub lookup for 6 hours so this never hits GitHub's API more than necessary, and any failure (no outbound internet, rate limit, etc.) just means the badge doesn't show — nothing else depends on it. New `GET /api/check-update` endpoint. Requested in #108.

## v4.0.8

### ✨ New Features

- **Rename a rule** — previously the only way to "rename" a rule was to recreate it from scratch and manually reassign every series by hand, since the rule name doubles as the identity of its Sonarr tag (`episeerr-<rule-name>`) on every series currently assigned to it. New "Rename" button on the Rules page (and `POST /api/rules/<name>/rename` for native clients): the new name inherits every setting automatically, every currently-assigned series is moved over with its per-series activity data preserved and its Sonarr tag re-synced, the default-rule pointer is repointed first if the renamed rule was the default, and the old rule + its now-unused Sonarr tag are deleted. Built on the same bulk-reassignment path the Rules page's existing "assign series to rule" already used, rather than new machinery. Guards against renaming/renaming-to the reserved `select`/`default` tags. Requested in #107.

  Live-testing this surfaced two real, pre-existing tag-sync bugs, both fixed as part of this work: (1) deleting a rule's Sonarr tag never invalidated `get_or_create_rule_tag_id()`'s 60-second tag cache, so renaming a rule and then renaming it back (or deleting a rule and recreating one under the same name) within that window would see the stale tag list, conclude the "new" tag already existed at its now-dead ID, and Sonarr's series PUT endpoint silently accepted the dangling reference instead of rejecting it. (2) `sync_rule_tag_to_sonarr()`'s tag-removal pass only ever stripped tags it could positively identify as `episeerr_*` by label — a tag ID that no longer exists in Sonarr at all looks identical to an unrelated user tag by that test, so once a dangling reference like the above existed, nothing ever removed it, even across repeated reconciliation. (`episeerr.py`, `episeerr_utils.py`)

- **Prefetch the next season before the current one finishes** — a `get_type: seasons` rule only ever started fetching the next season once the current one was fully watched, so the download always began cold right as the viewer finished. New "Prefetch next season" field on Create/Edit Rule (only shown for the Seasons type), a plain episode count: with it set to 2, the next season starts fetching once only 2 episodes remain in the current one instead of waiting for the finale. Defaults to 0 (unchanged behavior). From discussion on #105.

## v4.0.7

### 🐛 Bug Fixes

- **`/api/test-connection/tmdb` always returned HTTP 500** — `test_connection(service)` falls through to legacy per-service handlers when no plugin integration is registered for `service`, but those only covered `sonarr` and `tautulli`; for `tmdb` the function fell off the end and returned `None`, which Flask can't turn into a response. Saving the TMDB key still worked (separate code path), so this was purely the Test Connection button misfiring — new users testing a correct key saw a 500 and assumed it was wrong. Added a `tmdb` branch (same v3/v4 token detection as `get_tmdb_endpoint()`, hits `/3/configuration`) plus a generic 400 fallback for any other unrecognized service, so this code path can't silently return `None` again. Reported with the exact cause and fix already diagnosed - thanks @arcanepanther! (`episeerr.py`, #109)

- **Cleanup's Safety Status box could say "Live Mode: ACTIVE" while a `CLEANUP_DRY_RUN` env var silently queued every deletion for approval instead** — the global dry-run gate is actually `dry_run_mode` (DB, toggled on the Cleanup Scheduler page) OR'd with `CLEANUP_DRY_RUN` (an undocumented env var), but the Safety Status display only ever checked the DB value, so it had no way to reflect the env var overriding it. A user with `CLEANUP_DRY_RUN` set anywhere in their environment would see the UI promise live deletion while every run actually got queued instead - confusing with no visible cause. `/api/global-settings` now also reports `cleanup_dry_run_env`, and the Safety Status box shows "Global Dry Run: ENABLED (via CLEANUP_DRY_RUN env var)" when it's set, instead of the misleading live-mode message. Reported as #106. (`episeerr.py`, `templates/scheduler_admin.html`)

## v4.0.6

### 🐛 Bug Fixes

- **Assigning a `seasons`-type rule to a pending request always searched Sonarr episode-by-episode, never as a season pack** — `_apply_rule_to_selection_core` (the "assign this rule to the whole show" shortcut on the Pending Requests page, used by Plex/Trakt watchlist intake) always sent `EpisodeSearch` with every monitored episode ID regardless of `get_type`. The equivalent initial-add path for a direct Sonarr `SeriesAdd` webhook (`apply_initial_rule_selection` in `episeerr_utils.py`) already correctly sends `SeasonSearch` for `seasons` rules — the two implementations had drifted apart, and only the webhook path got the season-pack branch. Pending-request assignment now sends one `SeasonSearch` per season covered by the rule's `get_count`, matching the webhook path. Not related to #99 (watch-triggered re-searches are still deliberately per-episode) — this only affects the initial grab when a request is assigned a rule. Reported as #105. (`episeerr.py`)

## v4.0.5

### 🐛 Bug Fixes

- **Watched marks set outside a live playback webhook (e.g. watch history imported into Jellyfin/Emby from another source) were only ever caught at Episeerr startup** — `check_for_missed_watch_events()` already detects these correctly (it reads Jellyfin/Emby's own "played" state directly, not webhooks) and queues them for human review in the Pending Watch Events list, but it only ran once per restart. It now also re-runs on the same cadence as scheduled cleanup, so a long-running instance eventually surfaces these without needing a restart. Still never auto-replays anything - same human-review queue, same `reconcile_enabled` opt-in gate as before. From discussion #102. (`episeerr.py`)

## v4.0.4

### Other

- Added a small "☕ Support Episeerr" link to the sidebar footer and to the GitHub Release notes `release.sh` generates, for anyone who wants to support development.

## v4.0.3

### 🐛 Bug Fixes

- **A Keep window could end up with zero actual files if the watched episode itself had none** — Keep's anchor is strictly the webhook-reported watched position, which is correct and unchanged; but if that specific episode had no file for any reason (a race with an earlier cleanup pass, watched-status synced in from somewhere that isn't a local play), Keep would just silently leave the window empty rather than ensuring what it's meant to retain actually exists. "Keep N" should mean N episodes actually exist, not N positions that may or may not have files. When the rule wants the watched episode to stay present (`monitor_watched`, default True) and it has no file, Episeerr now actively monitors/searches for it (respecting the rule's own `action_option`, same as Get) instead of leaving it empty. Does not change which episode is kept, or the "remove everything before the watched position" rule - purely closes the gap between Keep saying it's keeping something and that thing actually being on disk. From discussion #102. (`media_processor.py`)

## v4.0.2

### 🐛 Bug Fixes

- **Jellyfin matched series by title only, with no fallback when display titles don't match Sonarr's exactly** — the Jellyfin integration resolved a watched episode's series purely via `get_series_id(series_name)`, a title string match, even though `get_series_id()` already supports TVDB-ID matching as its preferred, more reliable path (used elsewhere via the Sonarr webhook). Jellyfin's session data already carries the playing episode's `SeriesId`; a new `_resolve_series_tvdb_id()` resolves that to the series' TVDB ID via one extra lightweight Jellyfin API call (the *episode's* own TVDB ID isn't useful here — only the parent Series item carries the series-level one), and passes it into the existing `get_series_id(series_name, thetvdb_id=...)` call. Falls straight back to the exact same title match as before if the TVDB ID is missing or doesn't resolve to anything in Sonarr, so this is purely additive - no behavior change for anyone without clean TVDB metadata in Jellyfin. Verified live against a real Jellyfin + Sonarr pair before release. From discussion #102. (`integrations/jellyfin.py`)

## v4.0.1

### 🐛 Bug Fixes

- **Premiere's swap never actually happened if the new season's premiere hadn't aired-and-downloaded by the time a cleanup cycle saw it** — `reconcile_premiere_swaps()` only ever checked `hasFile`, never actually triggered a monitor/search for the newly-current season, so if it wasn't already downloaded nothing ever made it get downloaded. `reconcile_future_seasons()` couldn't fill that gap either, since `resolve_current_season()` only ever points at an already-aired season, so there's nothing for a `c` token to correctly match while the new season is still future - that function now explicitly skips `c`-token rules instead of silently failing to match. `reconcile_premiere_swaps()` now proactively monitors and searches the newly-current premiere the moment it's detected, while still holding off on evicting the old one until the new one is actually confirmed on disk. Reported against the real v4.0.0 code the same day it shipped - discussion #102. (`media_processor.py`)

- **Sonarr v5 beta rejects every rule tag Episeerr tries to create** — Sonarr v5 enforces `^[a-z0-9-]+$` on tag labels (lowercase, digits, hyphens only); Episeerr always built rule tags as `episeerr_<rule_name>`, and the underscore (plus any uppercase or underscores already in the rule name, e.g. `episeerr_Ended_unmonitor`) gets rejected outright. New tag creation silently failed, so new/renamed rules never got tagged in Sonarr, which cascaded into `sync_rule_tag_to_sonarr()` failures, drift detection moving series back to their old rule on the next reconcile, and `monitorNewItems` never getting set to `none`. Existing already-created tags were unaffected (Sonarr doesn't re-validate stored labels), so this only bit new rules going forward. New tags are now created as `episeerr-<rule-name>`, sanitized (lowercased, every non-`[a-z0-9-]` character collapsed to a hyphen) so they always pass Sonarr's validation on both v4 and v5. Tag resolution (`resolve_rule_from_tags`, `validate_series_tag`, delay-profile/select-tag detection, etc.) now accepts both the legacy `episeerr_` and new `episeerr-` prefixes, matching rule names tolerantly of hyphen vs. underscore, so nothing already tagged under the old format breaks. A new idempotent `migrate_legacy_episeerr_tags()` runs on every startup and renames existing `episeerr_*` tags to their sanitized form in place (same tag ID, so no series loses its association) — safe to run repeatedly, and harmless on v4 too since hyphens are valid there as well. Reported running Sonarr v5 beta 5.0.0.2635. (`episeerr_utils.py`, `episeerr.py`, #104)

## v4.0.0

### ✨ New Feature

- **"Premiere" — a new `always_have` rule pattern for catching up on a long-running show from the newest season instead of Season 1** — new `c` (current season) token: `sc` (whole current season) / `sce1` (just its premiere), re-resolved against Sonarr's actual air dates on every check rather than fixed at the moment the rule was applied. With `sce1`, the current season's premiere downloads and sits held, unwatched; if a newer season's premiere finishes downloading before you watch it, the old one is automatically dropped and the new one takes its place — repeating for as many seasons as show up, with no gap where neither is available. Watching whichever premiere is sitting there hands off into the same advance-on-finale behavior as `e1+` (Sequential Activation), continuing chronologically from that season rather than always from S1. `c` always tracks activation state and is never cleanup-protected while held, regardless of `+`/`-` — neither existing modifier combination gives "track it, but don't protect it while waiting," which this needs so Grace is free to evict a stale, never-watched premiere. New swap-eviction runs as its own cleanup phase (0.6), separate from the existing future-season reconciliation, since it specifically has to wait for the new season's file to be confirmed on disk before touching the old one. From discussion #102. (`media_processor.py`, `README.md`, `templates/edit_rule.html`, `templates/create_rule.html`, `templates/documentation.html`)

### 🐛 Bug Fixes

- **Any enabled Sonarr webhook trigger other than "On Series Add"/"On Grab" could silently reset an existing, already-tracked series back to Season 1** — `process_sonarr_webhook()` had no gate on `eventType`: anything that wasn't `Grab`/`Download` fell straight into the tag-detection → unmonitor → `apply_initial_rule_selection(starting_season=1)` pipeline meant only for a fresh add, as long as the series carried a resolvable rule tag. If a user enabled an extra trigger (e.g. "On Rename") on that connection, a Rename event on an existing series already past Season 1 would get unmonitored and reprocessed from Season 1 again, discarding its real progress. Added an explicit `eventType == 'SeriesAdd'` check instead of relying on the Sonarr-side trigger config alone. (`webhooks.py`, #100)

- **Scheduled cleanup logged a false ERROR every cycle** — `GlobalStorageScheduler`'s scheduled/manual cleanup runs call `media_processor.py` with no webhook argv, which `get_server_activity()` correctly falls through to cleanup mode for, but not before trying (and failing) to open a webhook payload file that was never going to exist in that mode, logging at ERROR and burying real errors in the log. Now recognized as the normal no-webhook-file case and logged at DEBUG instead. (`media_processor.py`, #103)

## v3.9.9

### 🐛 Bug Fixes

- **Applying a rule to a pending Jellyseerr request for a specific season (e.g. "Season 4 only") still monitored/searched Season 1** — `_apply_rule_to_selection_core()` (the "Apply Rule" button on the Pending Requests page) hardcoded `starting_season = 1` for both `always_have` and `get_type`/`get_count` processing, ignoring the season Jellyseerr actually requested. This was already fixed for the direct Sonarr-add webhook path (episeerr#74), but that fix was never carried into this second, separate code path when it was added afterward. Now parses `requested_seasons` from the stored pending request the same way the webhook path does, and uses it as the starting season throughout. (`episeerr.py`, #100)

### 🔧 Maintenance

- **Container memory grew continually over long uptimes with no single process restart point** — the single Gunicorn worker ran indefinitely with no recycling, so any slow per-request growth (heap fragmentation, connection objects, etc.) only ever accumulated for as long as the container stayed up. Added `--max-requests`/`--max-requests-jitter` so the worker restarts gracefully every ~2000 requests; all app state lives in SQLite/files, and the scheduler/background threads re-init on worker boot, so this is transparent. Reported at ~5GB RSS after a day of normal use before this change (#101) — hasn't been profiled to confirm this is the entire cause, but it's the standard fix for this exact symptom and carries no real downside for a lightly-trafficked self-hosted app. (`Dockerfile`, #101)

## v3.9.8

### 🐛 Bug Fixes

- **Full-season rules re-searched the season on every watch, so Sonarr could grab the pack again** — with `get_type: seasons` and action `search`, every watched event fired a `SeasonSearch` for the current season, even when the whole season was already downloaded, and any rule sent `EpisodeSearch` for episodes that already had files. On a watch event a seasons rule now means what it originally did: get the episodes left in the season (watched E5 of 10 → E6–E10), monitored and searched as individual episodes. Season-pack searches are back to being only for newly added series. Before searching, the requested episodes are looked up and any that already have a file are skipped; if they're all on disk, no search is sent. Monitoring is unchanged. (`media_processor.py`, #99)

## v3.9.7

### 🐛 Bug Fixes

- **`release_keep_on_finale` never released a finale when Sonarr had an announced-but-unaired next season** — the finale gate (`_has_next_season_available`) kept the keep window protected whenever *any* later-season episode had no file and a future or missing air date, so a single TBA placeholder (e.g. a next season a year out) held the watched finale on disk indefinitely. It was wrong in the other direction too: an ended show whose later seasons had real past air dates but no files counted as "no next season". Replaced with `_next_episode_ready()`, which answers the question the decision actually needs — can you continue watching right now? Protection is now kept only if the next season's first regular episode already has a file or is grabbed/downloading in Sonarr's queue; otherwise the finale is released the same way the no-next-season path always has been (grace period if `grace_watched` is set, immediate delete otherwise; `always_have`/`keep_pilot` anchors still protected). A search fired by the same watch event (get-next or sequential advance) doesn't count on its own, since it's async and may find nothing for an unaired episode — only a real queue entry does. If the queue can't be read, protection is kept rather than risking a delete. (`media_processor.py`, `templates/edit_rule.html`, #97)

- **Episode picker listed TMDB's episode numbering, so selections could match nothing in Sonarr** — the season and episode pages showed TMDB's seasons and episodes, but the selection is applied to Sonarr by season/episode number. When TMDB and Sonarr (TheTVDB) number a show differently, nothing got monitored: for Hunter x Hunter (2011), TMDB season 2 is episodes 63-136 while Sonarr's season 2 is 1-78, so ticking TMDB's "S2 121-136" logged "Episode 121 not found" for every episode. Once the series is in Sonarr, both pages now list Sonarr's own seasons and episodes (new `/api/sonarr/season/<series_id>/<season>` endpoint), with the absolute episode number shown next to each title. For Discover/Search requests, where the Sonarr add is deferred until episode selection, the season page now lists the seasons from the stored Sonarr series lookup instead of TMDB's, so shows TMDB lumps into one long season (common with anime) can still be picked by Sonarr's seasons (episode counts show as `?` until the series is added). It only falls back to TMDB when neither Sonarr source is available. Thanks @jornicornelese! (`episeerr.py`, `sonarr_utils.py`, `templates/episode_selection.html`, #98)

## v3.9.6

### 🐛 Bug Fixes

- **Adding a new show via the search bar and clicking Apply Rule could silently monitor/search nothing** — `_apply_rule_to_selection_core` fetched the newly-added series' episodes from Sonarr immediately after the `POST /series` call, but Sonarr creates episode rows asynchronously (`RefreshEpisodeService`) after that call returns, so the very next `GET /episode` could come back empty — computing zero episodes to monitor, with no error or warning logged. Now polls for up to 15 seconds until Sonarr actually has episodes for the series, and logs a warning (instead of silently doing nothing) if it still comes up empty, or if the rule's `get_type`/`get_count` genuinely matches no episodes. (`episeerr.py`, #95)

## v3.9.5

### ✨ Improvements

- **Plex watchlist TV adds ignored the "Auto-assign new series to default rule" setting** — a series added to Sonarr directly (no episeerr tag) already skips the review step when that global setting is on, but a watchlist-sync add always tagged `episeerr_select` unconditionally, forcing a manual rule/episode pick every time regardless of the setting. `add_tv_to_sonarr` now checks it too and tags straight to the configured default rule when enabled, so a watchlist add behaves the same as any other new-series entry point. Off by default (unchanged behavior) - only takes effect if you've already turned the global setting on. (`integrations/plex.py`)

## v3.9.4

### 🐛 Bug Fixes

- **A watchlist item that disappeared from Sonarr/Radarr after being synced was never re-added** — the Plex watchlist sync cached a terminal status (`already_exists`, `added_to_sonarr`, `added_to_radarr`, `pending_selection`) the first time an item was successfully processed and trusted it forever, so if that series/movie/pending-request later went away outside Episeerr's control (a manual delete in Sonarr, a rejected pending request), the sync kept skipping it on every future run even though it was genuinely no longer there — and still sitting on the user's Plex watchlist. Confirmed live: a show stayed skipped indefinitely after being removed from Sonarr. Now every sync run re-verifies those statuses against Sonarr/Radarr's actual current state instead of trusting the cache, and re-adds if it's genuinely gone. Only truly deliberate terminal states (`watched`, `cleaned_up`) still hard-skip, since those represent an intentional decision that re-adding would fight. To keep this from costing a full-library fetch per watchlist item, `check_exists_in_sonarr`/`check_exists_in_radarr` now accept a pre-fetched list, and `sync_watchlist` fetches each once per run instead of once per item. (`integrations/plex.py`)

## v3.9.3

### 🐛 Bug Fixes

- **v3.9.1's `monitorNewItems` fix (issue #93) never reached already-assigned series** — it only ran inside `sync_rule_tag_to_sonarr`, which is only called on rule assignment/reassignment, so a series whose tag already matched config was never touched again. Confirmed live by a reporter: 100 of 101 managed series were still on Sonarr's `"all"` default two days after upgrading to v3.9.1. Added `ensure_monitor_new_items_off()`, now called from `reconcile_series_drift`'s no-drift ("matches") branch — the same path the daily reconciliation sweep and every watch event already run for every managed series — so existing installs get swept without any manual per-series action. (`episeerr_utils.py`, #93)

## v3.9.2

### 🐛 Bug Fixes

- **Jellyfin connections broke on Jellyfin 12+** — Jellyfin 12 disabled legacy auth by default, so it stopped accepting the `X-Emby-Token` header and `?api_key=` query param Episeerr used for every Jellyfin request; only `Authorization: MediaBrowser Token="..."` still works. Added a shared `media_server_auth_headers()` helper that sends both, so Jellyfin 12+ and Emby/pre-12 Jellyfin both keep working. Also fixed the `/api/integration/jellyfin/art` poster/thumbnail proxy, which relied entirely on the now-dead `?api_key=` param with no header fallback. (`episeerr_utils.py`, `integrations/jellyfin.py`, `dashboard.py`, `reconcile.py`, `movie_processor.py`, #94)

### ✨ Improvements

- **Dashboard "Recently Requested" only ever showed Jellyseerr requests** — the activity feed's add/request entry was populated exclusively from a Jellyseerr-specific request file, so anything added directly via Sonarr/Radarr, Xadarr, or Episeerr's own add flow never showed up there. The Sonarr/Radarr webhook handlers already fire for any new series/movie regardless of source, so the activity event is now logged from there instead — generically, with Jellyseerr's richer (season) data preserved when present. (`activity_storage.py`, `webhooks.py`, `dashboard.py`)

## v3.9.1

### 🐛 Bug Fixes

- **Sonarr could silently grab episodes far outside a rule's intended window** — Sonarr's own `monitorNewItems` setting (`"all"` by default) independently monitors any episode a metadata refresh adds to an already-monitored season, regardless of what the rule actually wants. Episeerr only reacts to watch events, so an episode (or a whole newly-discovered season) that appears between two watch events was never seen and stayed monitored indefinitely — if a release existed, Sonarr's own RSS would grab it. Confirmed live on three real shows: `reconcile_future_seasons`' own "premiere caught" logic (which legitimately monitors just the season premiere) left the rest of that season vulnerable once Sonarr marked it monitored; separately, its `last_season + 1` deferral (skip a season assumed to be handled by the finale-advance webhook later) left that season completely unprotected in the meantime. Every Episeerr-managed series now has `monitorNewItems` set to `"none"` whenever its rule tag is synced — Episeerr's own reactive and scheduled reconciliation already independently decide what should be monitored, so this only removes a source of conflict, not a needed capability. (`episeerr_utils.py`, #93)
- **Assigning a rule to an already-pending series left a stale "needs attention" entry behind** — a series resolved outside Episeerr's own flow (e.g. a manual grab via a raw Sonarr search) and then assigned a rule through the plain "existing series" path never had its pending-request entry cleared, since nothing in that path called the cleanup function. It now does. (`episeerr.py`)

## v3.9.0

### 🐛 Bug Fixes

- **Blank "Unknown error occurred" on Pending Requests when TMDB wasn't configured** — `get_pending_requests()` returned `success: false` with no `error` field when `TMDB_API_KEY` was unset, so the frontend's generic fallback message showed instead of anything actionable. Now returns a real message pointing at Settings. (`episeerr.py`, #73)

## v3.8.9

### 🐛 Bug Fixes

- **`reconcile_future_seasons` could permanently skip a season's premiere if you'd already finished the prior season's finale before the new season existed** — the `last_season`-deferral check assumed "next season after `last_season`" always meant the user was still mid-season and the normal get-next webhook would eventually handle it. If that webhook had already fired months earlier (finale watched before the new season aired), it was never coming again, so the premiere just sat unmonitored indefinitely. Now only defers when the tracked position genuinely hasn't reached that season's finale yet. (`media_processor.py`)

## v3.8.8

### 🐛 Bug Fixes

- **Season premiere reconciliation regressions and gaps, fixed together** — `reconcile_future_seasons` no longer permanently skips a premiere it previously passed over; plain episode-count rules with no `always_have` expression now also get their season premiere caught (previously only `always_have` rules did); catching a premiere restores series-level monitoring instead of leaving a leftover `monitored: false` inconsistency that hid the show from calendar-based upcoming views; rewatching an earlier episode no longer regresses the tracked position; and catching a premiere now sends a Discord notification instead of happening silently. A "caught up" dormant-cleanup exemption added during this work was reverted after landing — the premise behind it didn't hold up. (`media_processor.py`)
- **Jellyfin webhook docs were missing a required header** — setup instructions never mentioned that Jellyfin's webhook plugin needs an explicit `Content-Type: application/json` request header, without which Jellyfin silently rejects the webhook. Also flipped the documented recommendation: Mode B (webhook-triggered polling) is now called out as recommended for most users, with Mode A (continuous PlaybackProgress webhook spam) marked advanced. (`integrations/jellyfin.py`, `templates/documentation.html`, `README.md`)

## v3.8.7

### ✨ Improvements

- **Dashboard stats bar is now collapsible** — the slim stats-pill row collapses by default and remembers your preference (`localStorage`), matching the existing pattern already used by the watchlist/calendar sections. (`templates/dashboard.html`)
- Added Plex watchlist sync documentation. (`docs/features/plex-watchlist-sync.md`)

## v3.8.6

### 🐛 Bug Fixes

- **Trakt token refresh race condition** — Trakt's refresh tokens are single-use, so multiple threads (dashboard widget load, scheduled sync, a manual Sync click) deciding a refresh was needed around the same moment — e.g. right after a container restart — could race: whichever request won got the fresh `refresh_token`, and any concurrent request retrying with the now-dead token got a 400, risking wedging the integration until manual re-auth. Added a lock plus a re-check of fresh DB state after acquiring it, so only one thread ever actually calls Trakt's token endpoint per expiry window. (`integrations/trakt.py`)

### ✨ Improvements

- **Per-integration dashboard pill opt-out** — each integration's Setup card now has a "Show pill on Dashboard" checkbox; defaults to shown so nothing changes unless you touch it. (`dashboard.py`, `templates/setup.html`)

## v3.8.5

### 🔧 Internal

- **Cleanup subsystem refactor** — Grace Watched and Grace Unwatched cleanup now share their Phase-1 eligibility scan (`_scan_grace_candidates()`) instead of duplicating it, and all three cleanup tiers (Grace Watched, Grace Unwatched, Dormant) now accept a shared `series_lookup` so a single cleanup cycle fetches Sonarr's series list once instead of once per phase (`_fetch_sonarr_series_lookup()`). When `global_storage_min_gb` is configured, all three tiers now process series oldest-inactivity-first and stop as soon as free space clears the threshold — previously this incremental behavior only applied to Dormant. Clarified that `keep_pilot` is a permanent breadcrumb that survives even Dormant cleanup by design, unlike `always_have`, which Dormant intentionally bypasses. (`media_processor.py`, `README.md`)

## v3.8.4

### 🐛 Bug Fixes

- **Disabling a service didn't stop its background sync** — toggling a service off in Setup only flipped the DB flag; it never told the integration to stop. Plex/Trakt's watchlist-sync scheduler kept polling (and erroring on stale config) after being "disabled." The toggle now calls the integration's start/stop hook so disabling actually disables. (`episeerr.py`)
- **No way to fully remove a service's saved config** — switching media servers (e.g. Plex → Jellyfin) left the old config in place with no way to clear it, so it kept getting polled with stale/wrong values. Each integration card in Setup now has a Remove button that deletes its saved config, stops any running scheduler, and cleans up the matching auto-added quick link. (`episeerr.py`, `settings_db.py`, `templates/setup.html`)

## v3.8.3

### 🐛 Bug Fixes

- **Tautulli "Playback Start" did nothing for non-held series (regression from v3.7.18)** — the v3.7.18 fix for #62 (full watched-processing on playback start deleting the episode being played) correctly made the guard fire, but the guard suppressed *everything* on non-held playback start, including the harmless next-episode prefetch that #62 also asked for. Playback start now runs in **prefetch-only** mode instead: the next episode is staged immediately, while everything triggered by *finishing* an episode (keep-window deletion, finale keep-release, sequential season advance, series-ended unmonitor, unmonitoring the current episode) still waits for the "Watched" event. Held (`+` modifier) series are unchanged — their activation episode still releases the hold and processes fully on play start. Movies are unaffected (nothing to prefetch). Configuring "Playback Start" in Tautulli remains entirely optional — watch detection itself is unaffected either way, unlike Jellyfin/Emby's polling mode which does depend on it. Contributed by @smoochy. (`integrations/tautulli.py`, `media_processor.py`)

## v3.8.2

### 🐛 Bug Fixes

- **Watched events silently stopped fetching next episodes (regression from v3.8.1)** — v3.8.1 switched the Jellyfin/Emby/Tautulli/Plex integrations to write each webhook's payload to a per-event randomized temp filename instead of a shared fixed one, to stop concurrent watch events from clobbering each other's file. `media_processor.py` was never updated to read that path, so every watched event fell through to cleanup mode instead of being processed — next episodes stopped being fetched entirely for anyone on v3.8.1. `media_processor.py` now reads the per-event file it's actually handed, falling back to the old fixed path for cleanup/manual runs. (`media_processor.py`)
- **Per-event temp files were never cleaned up** — a side effect of the same v3.8.1 change: unlike the old shared fixed filename (which just got overwritten each time), the new per-event files had nothing removing them, so `/app/temp/` would accumulate one JSON file per watch event indefinitely. Each integration now deletes its temp file once `media_processor.py` returns. (`integrations/jellyfin.py`, `integrations/emby.py`, `integrations/tautulli.py`, `integrations/plex.py`)

## v3.8.1

### 🐛 Bug Fixes

- **Concurrent webhook events could clobber each other's temp file** — Plex, Jellyfin, and Tautulli integrations all wrote the per-event payload to a fixed filename (`data_from_server.json`) before handing off to `media_processor.py`. Two watch events firing close together (e.g. two viewers, or a native webhook + Tautulli both reporting) could race and have one overwrite the other's file mid-read. Now each event gets a unique temp filename and passes its path explicitly to `media_processor.py` instead of relying on a shared default. (`integrations/plex.py`, `integrations/jellyfin.py`, `integrations/emby.py`, `integrations/tautulli.py`)

### 📱 New: Companion App (Optional)

[EpiseerrApp](https://github.com/vansmak/EpiseerrApp) is now available — an Android client (phone or Android TV) for managing rules, pending approvals, and service config without opening a browser. Entirely optional; Episeerr runs fully without it. See [README](README.md#companion-app-optional) for install instructions.

---

## v3.8.0

### ✨ New Features

- **Hold Automation (Vacation Mode)** — a single toggle on the Scheduler / Global Settings page that pauses everything: webhook-triggered episode processing, scheduled/manual cleanup, and movie cleanup. Gated at the single choke point `media_processor.main()` already runs every webhook and cleanup call through, so grace/dormant inactivity rules simply don't fire while held — no more coming back from vacation to a show deleted because nobody watched it while you were away. (`media_processor.py`, `episeerr.py`, `templates/scheduler_admin.html`)
- **Missed watch-event detection** — once at startup, Episeerr checks Plex/Jellyfin/Emby/Tautulli's own watch history for anything newer than what's on record, and — deliberately — does **not** replay it automatically. Every source has some gap between its own definition of "watched" and Episeerr's configured detection threshold, so an inferred replay could quietly do the wrong thing. Instead, anything found lands as a **pending watch event** (new section on the Pending Deletions page) for you to **Process** (run it through the exact same path a live webhook would have) or **Clear** (ignore it). Off by default (`reconcile_enabled`). (`reconcile.py`, `pending_watch_events.py`, `templates/pending_deletions.html`)
- **`episeerr_delay` startup safety net** — a second, always-on startup check (no toggle, no inference involved) for any series still carrying the `episeerr_delay` tag, which can only happen if a live `SeriesAdd` webhook never got to process it (Episeerr was down at the time). Cancels anything Sonarr already grabbed while waiting, then runs the same rule logic the live webhook would have. (`reconcile.py`)
- **`episeerr_default` tag now resolves dynamically** to whichever rule is currently set as your default (`config['default_rule']`), instead of only matching a rule literally named "default" — so renaming your default rule doesn't silently break tagging with `episeerr_default`. Otherwise behaves exactly like any other rule tag: not bound to a delay profile, swapped for the real resolved rule tag once processed. Pair it with `episeerr_delay` yourself (same as any rule tag) if there's a chance Episeerr might be down when you apply it.

### 🐛 Bug Fixes

- **Sonarr tag-based drift detection and orphan recovery didn't know about `episeerr_default`'s dynamic resolution** — `validate_series_tag()` and `reconcile_series_drift()`'s orphan-recovery branch each had their own older, separate tag-matching logic that only recognized a rule literally named "default." A series tagged `episeerr_default` on an install where the default rule had been renamed away from "default" would fail orphan recovery every single cleanup cycle, and drift-detection would never notice or correct it. Both now resolve through the same shared `resolve_rule_from_tags()` the live webhook handler and the `episeerr_delay` sweep already use, so all four reconciliation paths agree. (`episeerr_utils.py`)

### 🔧 Internal

- Extracted the ~200-line inline rule-processing block from the live Sonarr `SeriesAdd` webhook handler into shared `episeerr_utils` functions (`resolve_rule_from_tags`, `ensure_series_tracked_under_rule`, `apply_initial_rule_selection`) so the live webhook path, the `episeerr_delay` startup sweep, and drift detection can never drift apart from each other again. (`webhooks.py`, `episeerr_utils.py`)

---

## v3.7.18

### 🐛 Bug Fixes

- **The v3.7.16 fix for the "episode you're watching gets deleted" bug (#62) didn't actually work — Tautulli "Playback Start" webhooks still ran the full watched pipeline and deleted the episode mid-playback, even after upgrading.** Root cause: the guard checks `data.get('notification_type') == 'playback start'`, and both the README's and in-app documentation's JSON templates told users to populate that field with `"notification_type": "{notification_type}"` — but `{notification_type}` isn't a real Tautulli placeholder. Tautulli sends the literal, unsubstituted text `"{notification_type}"` back verbatim, which never equals `'playback start'`, so the guard never fired regardless of which webhook URL was configured. Fixed: the README's "Playback Start" agent template now uses a hardcoded literal `"notification_type": "playback start"` (no braces — not a placeholder, so it can't fail to substitute) and the field has been dropped entirely from the "Watched" agent template, where it was doing nothing. Also updated the in-app documentation page and the route handler's docstring to match. (`README.md`, `templates/documentation.html`, `integrations/tautulli.py`, #62)

---

## v3.7.17

### 🐛 Bug Fixes

- **Approving a queued deletion hung the request forever — browser eventually threw "NetworkError when attempting to fetch resource," and the whole service went unresponsive until restarted** — regression from v3.7.15's fix. `approve_deletions()` holds `pending_lock` (a plain, non-reentrant `Lock`) for its whole body, and while still holding it, called `delete_episodes_immediately(..., rule_dry_run=False)` to force a real delete. But that function's dry-run check is `global_dry_run or rule_dry_run` — forcing only the rule-level flag doesn't help when `dry_run_mode` is on globally (the default for new installs), so it still routed into the queueing branch, which calls back into `add_to_pending_deletions()` — which itself takes `pending_lock`. Re-acquiring a lock the same thread already holds blocks forever, and once enough threads pile up waiting on it (1 worker/8 threads since v3.7.14), the whole app stops responding. Fixed: `delete_episodes_immediately()` now takes a `force=True` param that bypasses both global and rule dry-run outright, which `approve_deletions()` now passes; `approve_deletions()` also no longer holds `pending_lock` across the delete call, so this class of deadlock can't happen via any future path either. (`media_processor.py`, `pending_deletions.py`, #35)

---

## v3.7.16

### 🐛 Bug Fixes

- **A Tautulli "Playback Start" webhook sent to the legacy `/webhook` route was processed as a full watched event, which could delete the episode you just started playing** — the newer `/api/integration/tautulli/webhook` route already guarded playback-start events (only acting on them for a held `e1+`-style activation, ignoring them otherwise), but that guard lived in the route handler, not in the shared `process_watch_event()` it calls. The legacy `/webhook` route (still the one many existing Tautulli setups point at) calls `process_watch_event()` directly and had no such guard, so a playback-start on a non-held series ran the full watched pipeline — updating activity to the just-started episode, unmonitoring it, and running keep-window/finale-release cleanup on it. On a season finale with `release_keep_on_finale` enabled and no `grace_watched` set, this deleted the file mid-playback. Fixed: the guard now lives inside `process_watch_event()` itself, so every caller (including the legacy route) is protected; the integration route's duplicate copy of the same logic was removed. (`integrations/tautulli.py`, #62)

---

## v3.7.15

### 🐛 Bug Fixes

- **Approving a queued deletion did nothing — "Successfully deleted 0 episode(s)", episode reappears in the queue next cleanup run** — regression from v3.7.12's dry-run fix. `pending_deletions.approve_deletions()` still called `delete_episodes_immediately()` with its old positional shape (`episode_file_ids, False, series_title`), which doesn't match the new signature (`episodes, series_id, series_title, ...`). Since `episodes` was expected to be a list of dicts but got bare file-ID ints, the first `.get()` call raised immediately — silently swallowed by the batch's exception handler, so nothing was deleted and no real error surfaced. Fixed: `approve_deletions()` now builds proper episode dicts and calls the current signature, explicitly forcing `rule_dry_run=False` since approving from the queue is the explicit confirmation to delete regardless of the dry-run setting that queued it. (`pending_deletions.py`, #35)

---

## v3.7.14

### 🐛 Bug Fixes

- **Config changes (Sonarr URL/key, service toggles) only ever took effect for about half of requests, randomly, until a full restart** — the container ran 2 gunicorn worker processes, each with its own Python memory. `reload_module_configs()` (used by Save and by the service toggle) only reloads modules in whichever single worker handled that request; the other worker kept serving stale `SONARR_URL`/`SONARR_API_KEY` until it happened to reload independently, which without a second config change never happens. Since gunicorn round-robins requests across workers, this looked like intermittent failures (e.g. the Xadarr library browser's Sonarr-backed Shows tab going empty while Movies kept working) that a full restart always "fixed" by resetting both workers to the same state. Fixed: switched from 2 sync workers to 1 worker with 8 threads (`gthread`), so there's only one process/memory space — no more divergence — while still handling concurrent requests (including long-lived SSE streams) without blocking. (`Dockerfile`)

---

## v3.7.13

### 🐛 Bug Fixes

- **Service enable/disable toggles on the Setup page silently did nothing for most services** — `POST /api/toggle-service/<service>` ran a bare `UPDATE` that assumed a `services` row already existed. Anyone who configured a service (Sonarr, Radarr, Jellyfin, Plex, Tautulli, Emby) via env vars instead of saving it through the Setup UI had no row for the toggle to update, so it 404'd and the checkbox silently snapped back — looking exactly like the toggle didn't work. Fixed: the toggle now seeds a row from that service's existing env-var config when none exists yet. (`episeerr.py`, #82)
- **Disabling a service didn't actually stop it from running if env vars were also set** — `get_service()` returns `None` both when a row doesn't exist *and* when a row exists but is disabled, and every `get_<service>_config()` helper treated `None` as "fall back to env vars" either way. So toggling a service off only changed the Setup page's badge; anything reading its config directly (webhooks, dashboard, movie/media processors) kept using the env-var config regardless. Fixed: added `is_service_disabled()` and each getter now checks it before falling back to env vars, so an explicit disable is actually honored. (`settings_db.py`)
- **Sonarr toggle didn't take effect until clicking Save** — `SONARR_URL`/`SONARR_API_KEY` are loaded once into module-level globals at startup and were only refreshed by the existing Save flow's `reload_module_configs()` call. Toggling updated the DB but not the live in-memory connection. Fixed: the toggle route now calls `reload_module_configs()` too. (`episeerr.py`, #82)
- **Re-enabling a service left its badge stuck on "Disabled"** — `toggleServiceEnabled()` only had a code path to set the "Disabled" badge, none to restore it on re-enable. Fixed: a successful enable now reloads the page, which recomputes the real Connected/Not Connected/Disabled state server-side. (`templates/setup.html`)

---

## v3.7.12

### 🐛 Bug Fixes

- **Dry-run queueing for Keep Rule and Grace/Dormant cleanup silently dropped every episode** — after v3.7.10 taught `delete_episodes_immediately()` and `delete_episodes_in_sonarr_with_logging()` to check dry-run before deleting, both functions tried to resolve the episode info needed to queue an approval by looking up `episodeIds` on Sonarr's `episodefile/{id}` endpoint, which isn't reliably populated. Every episode was logged as "cannot resolve episode info — skipping" and never reached the pending-approval queue, so dry run stopped deletions but left nothing to review or approve. Fixed: both functions now take the episode data their callers already have on hand (from the same `/api/v3/episode?seriesId=` fetch that decided what to delete) instead of re-deriving it from Sonarr. (`media_processor.py`, #35)

---

## v3.7.10

### ✨ Configurable Quality Profiles

Sonarr and Radarr now have a **Preferred Quality Profile** dropdown in setup, replacing the old "enter the numeric ID" text field for Radarr and adding the option for Sonarr entirely.

- Setup page auto-populates the dropdown from the live Sonarr/Radarr API; no need to look up profile IDs
- Selected profile is used by all automatic adds: Trakt sync, Plex watchlist sync, Discover adds, and manual series prep
- Falls back to the first available profile if none is saved, with a log warning

### 🎨 Black & Gold Theme

New `data-theme="black-gold"` — pure black background with rich gold accents. Available in the sidebar theme switcher. Gold frame touches on cards, nav bar, modals, and sidebar border.

### 🐛 Bug Fixes

- **Trakt watchlist "Added" badge never progressed to "Available"** — items added to Sonarr/Radarr by Trakt sync were permanently stored as `added_to_sonarr`/`added_to_radarr` in the sync file, and `get_watchlist_with_status` used that stored status without ever rechecking. Fixed: when the stored status is `added_to_radarr`, a live Radarr check verifies `hasFile`; for `added_to_sonarr`, checks `episodeFileCount > 0`. Badge automatically promotes to "Available" on the next dashboard load after the file lands. (`integrations/trakt.py`)
- **Keep Rule real-time deletions ignored both global and rule-level dry-run** — `delete_episodes_immediately()`, used by the webhook-triggered "episodes leaving keep block" and season-finale cleanup paths, deleted episode files straight from Sonarr with no dry-run check at all (unlike the scheduled Grace/Dormant cleanup path, which already checked both flags). Enabling dry run no longer stopped these deletions when triggered by a watch webhook. Fixed: it now checks global `dry_run_mode` and the rule's `dry_run` flag and queues the deletion for approval instead of deleting live, matching the scheduled cleanup path. (`media_processor.py`)
- **Caught-up airing shows never received newly aired episodes** — `episeerr_default` was bound as one of the three "control tags" on the Sonarr delay profile alongside the genuinely transient `episeerr_select`/`episeerr_delay`, but it's actually the shipped `default` rule's own permanent tag, same as `episeerr_one_at_a_time` or any custom rule tag. Any series left on the `default` rule therefore had its automatic/RSS grabs held forever instead of just during initial processing: once a user caught up on an airing show, no watch event ever fired again to trigger Episeerr's own search, so newly aired episodes silently never downloaded. A coupled bug in `validate_series_tag()`/`reconcile_series_drift()` also misread a correctly-tagged `episeerr_default` series as having no tag at all, causing a redundant tag-restore loop on every reconciliation pass. Fixed: `default` is no longer special-cased and now behaves like every other rule (temporary hold only during initial select/processing, normal RSS afterward). Self-heals existing installs on next restart. (`episeerr_utils.py`)

---

## v3.7.7

### ✨ Trakt Integration

Episeerr can now sync your Trakt watchlist to Sonarr/Radarr.

- **OAuth device code flow** — no browser redirect needed; generate a code in setup, approve it on Trakt.tv, poll confirms and saves tokens automatically
- **Watchlist sync**: fetches shows and movies from Trakt watchlist and adds them to Sonarr/Radarr using the same rule-assignment logic as other integrations
- **Dashboard widget** — poster card strip on the dashboard showing your Trakt watchlist with Sonarr/Radarr status badges; click a card to remove it from Trakt
- **Token auto-refresh** — access token silently refreshed on expiry using the stored refresh token; no re-auth needed

### ✨ Service Enable/Disable Toggle

Integration cards on the setup page now have an enable/disable toggle that persists without clearing configuration.

- Toggle fires `POST /api/toggle-service/<service>` with `{"enabled": true/false}` and updates the `services` DB row without touching any other config fields
- `get_service()` already filters `WHERE enabled = 1`, so disabled services are automatically excluded from all polling, cleanup, and webhook dispatch

### 🐛 Bug Fixes

- **Grace period cleanup ignored global dry-run mode** — `delete_episodes_in_sonarr_with_logging` only checked the rule-level `dry_run` flag; the global `dry_run_mode` setting was not consulted. Fixed by loading `global_settings` and ORing both flags — if either is true the deletion is queued for approval rather than executed live. (`media_processor.py`)
- **`parse_date_fixed` date parsing failures on non-standard Sonarr timestamps** — added a multi-method parser that handles UTC `Z` suffix, fractional seconds (stripping milliseconds before re-parsing), and timezone-naive ISO strings. Prevents cleanup runs from silently skipping files with timestamps Sonarr emits in edge cases (e.g. items added during DST transitions). (`media_processor.py`)

---

## v3.7.6
fixed movie rule edit delete navigation
## v3.7.5

### ✨ Movie Rules

Episeerr now manages Radarr movies via a dedicated **Movie Rules** system, separate from series rules.

- **Movie Rules page** (`/movie-rules`): create rules that associate a Radarr tag (`episeerr-<rule>`) with cleanup behaviour
- **Grace Watched**: delete a movie N days after it was last watched (source: Plex, Jellyfin, Emby, or Tautulli)
- **Dormant**: delete a movie N days after it was added to Radarr when no watch history is found at all
- **Watch history cache** built once per cleanup run using a priority chain — Plex / Jellyfin / Emby (TMDB ID exact match) → Tautulli (title-normalized fallback); Radarr added-date is only used as the fallback for truly unwatched (dormant) movies
- **Radarr webhook** (`/radarr-webhook`): connect in Radarr Settings → Connect → Webhook; when a movie is added with no episeerr tag, Episeerr auto-applies the configured default movie rule tag
- **Default movie rule**: mark any rule as the default in the Movie Rules UI; auto-tagging on addition only fires when a default is set
- **Library movies tab**: movies tab in the library shows all Radarr movies with their assigned rule; rule can be assigned/changed from the drawer
- **Pending Deletions integration**: movies flagged by cleanup appear in Pending Deletions with approve/reject support; `require_approval` and `dry_run` flags work identically to series rules
- **Rules Summary** on the admin scheduler page now shows series and movie rule counts separately

### 🐛 Bug Fixes

- Fixed Radarr tag validation — tags now use hyphens (`episeerr-rule-name`) instead of underscores; Radarr enforces `^[a-z0-9-]+`
- Fixed gunicorn two-worker race condition on tag creation: tag-create now retries a GET on `UNIQUE constraint` failure and returns the existing tag
- Fixed series rule/status filter bars remaining visible when switching to the Movies tab (Bootstrap 5 `!important` specificity — now uses `style.cssText`)
- Fixed `/scheduler` page 500 — wrong `url_for('pending_deletions')` → `url_for('view_pending_deletions')`
- Fixed `loadRecentActivity` null guard — referenced `#recent-activity` div that was removed in a prior refactor
- Fixed movie rule Edit button — `tojson` in double-quoted HTML attribute terminated the attribute early; changed to single-quoted `onclick='...'`

---

## v3.7.2

### ✨ Universal Sidebar Search

A persistent search bar now lives in the sidebar, accessible from any page via the input or `Ctrl+K`.

- **Tier 1 (instant):** settings index, nav index, quick links, and watch history — resolved from local data with no network calls
- **Tier 2/3 (parallel):** fans out concurrently via `ThreadPoolExecutor` to Sonarr, Radarr, Plex, Jellyfin, Emby, TMDB, Jellyseerr, Tautulli, and Docker containers
- Results grouped by source with poster art, media-type badges, and direct action links
- Modal TMDB search (Ctrl+K / search icon) is now TMDB-only via `/api/discover/search`; full library/history search is handled by the new `/api/search` and `/search` page route
- `Ctrl+K` keyboard shortcut focuses the sidebar search input from anywhere (`episeerr.py`, `templates/base.html`)

### ✨ Emby & Jellyfin Now Playing widget

Both Emby and Jellyfin now show a **Now Playing** widget on the dashboard alongside the existing Plex widget.

- Pulls active sessions via `/Sessions`; shows poster thumbnail, series/episode title, progress bar, and player name
- Widget is hidden automatically when no session is active or the server is unreachable
- Favorites count pill displayed in the dashboard header pill row
- Poster art is proxied through Episeerr (`/api/integration/{emby,jellyfin}/art`) to avoid mixed-content/HTTPS errors when Episeerr is served over HTTPS but media servers are on HTTP (`emby.py`, `jellyfin.py`)

### 🐛 Bug Fixes

- **`process_always_have` ignores requested season for `e1+` rules** — in sequential mode, the function always started from the lowest-numbered season regardless of the season specified in the SeriesAdd webhook. Added `starting_season` parameter; sequential mode now uses the requested season and falls back to the lowest-numbered season only if the requested one isn't present. (`media_processor.py`, `webhooks.py`)
- **SeriesAdd webhook does not respect held state from `+` modifier** — when a new series was added under a rule with an `always_have` `+` modifier (e.g. `e1+`), `process_always_have` correctly grabbed E1 and wrote `activation_seasons[1] = 'held'`, but the SeriesAdd handler continued into normal get-count processing (fetching E2, etc.) before the held gate was checked. Fixed by reloading config after `process_always_have` runs and skipping the entire episode-fetch/monitor/search block when any season is in held state — matching the activation gate that already existed in `process_episodes_for_webhook`. (`webhooks.py`)
- Dashboard widget containers are now hidden (`display: none`) when an integration returns no data or the fetch fails, instead of leaving a blank box. (`templates/dashboard.html`)

---

## v3.7.0

### ✨ Jellyfin & Emby favorites on the dashboard

Jellyfin and Emby users now have a favorites section on the dashboard, sitting alongside the existing Plex Watchlist row.

- Fetches favorited Series and Movies from `/Users/{id}/Items?Filters=IsFavorite` using the configured API key
- Displays poster art, title, year, and a media-type badge — scrollable horizontal strip, same layout as the Plex Watchlist
- **Click a poster** → opens the TMDB detail modal (overview, rating, genres) using the item's `ProviderIds.Tmdb` metadata
- **Click the TV/film badge** (top-left of poster) → removes the item from favorites in Jellyfin/Emby (`DELETE /Users/{id}/FavoriteItems/{itemId}`) and fades it out, matching the Plex remove-from-watchlist interaction
- Section is hidden automatically when no favorites exist; only appears when data is returned
- Collapsible with state persisted in `localStorage`
- No Sonarr/Radarr sync — Jellyfin/Emby favorites represent items already in the library, not a download queue, so syncing is intentionally omitted
- Jellyfin section uses a purple heart badge; Emby uses teal to visually distinguish them
- New routes: `GET /api/integration/jellyfin/favorites`, `POST /api/integration/jellyfin/favorites/remove` and equivalents for Emby

### 🐛 Bug Fixes

- Fixed `pending_deletions.json` entries being written with `episode_number: 0`, `episode_id: null`, and title `S1E0` when the dry-run deletion queue path encountered an episode file whose `episodes` array was empty. The root cause was relying on a `episodes` key that Sonarr does not reliably populate on `/api/v3/episodefile/{id}` responses. The fix reads `episodeIds` instead and resolves the real episode via `/api/v3/episode/{id}`, giving the correct season, episode number, and title. Files where `episodeIds` is empty or the lookup fails are now skipped with a warning log rather than queued with placeholder data. (`media_processor.py`)
- Fixed `get_sonarr_latest_file_date()` returning only a timestamp and causing the Sonarr file-date fallback path in `get_activity_date_with_hierarchy()` to hardcode `season=1, episode=1` for all series. The function now resolves the actual episode for the latest file via `episodeIds` → `/api/v3/episode/{id}` and returns `(timestamp, season, episode_number, episode_id)`. The caller uses the real values, so grace-period cleanup decisions are based on the correct last-file episode rather than always treating the series as if only S1E1 had been seen. (`media_processor.py`)

---

## v3.6.9

### 🐛 Bug Fixes

- Fixed cleanup job returning 401 from Sonarr `/api/v3/episodefile` for every series — `get_sonarr_latest_file_date()` was sending `X-Api` instead of `X-Api-Key` in the request header, so Sonarr never received the API key. All other Sonarr calls used the correct header name; only this function was affected. (`media_processor.py`)
- Fixed series lookup missing localized/alternate titles — `get_series_id()` now checks each series' `alternateTitles` array from Sonarr as a fallback when the primary title match fails. Titles are normalized (lowercase, punctuation stripped, whitespace collapsed) before comparison, so names like "Es - Welcome to Derry" correctly match Sonarr's "Es Welcome To Derry" alternate title. (`media_processor.py`)

---

## v3.6.8

### ✨ Playback start activation for `+` modifier

When any integration receives a **playback start** event for the activation episode of a series in held state (i.e. using the `+` modifier), the hold is released and the rule executes immediately — without waiting for the watch-completion threshold to be met.

- **Plex**: fires on `media.play` for all detection methods (polling, scrobble, stop+threshold). Marks the episode as processed so later threshold/scrobble events don't double-fire.
- **Jellyfin**: fires on `SessionStart` / `PlaybackStart` for all detection methods (polling and progress). Marks the tracking key so the stop handler and polling thread don't double-fire.
- **Emby**: fires on `playback.start` / `SessionStart`. Same tracking-key dedup as Jellyfin.
- **Tautulli**: fires on `Playback Start` notification type. Requires `"notification_type": "{notification_type}"` in the JSON template and a separate "Playback Start" notification agent (see setup below). Existing "Watched" webhook behaviour is completely unchanged.

All other series and rules are entirely unaffected — the check is a no-op for anything not in held state with a `+` modifier.

**New shared function:** `is_held_activation_episode(series_name, season, episode)` in `media_processor.py` — single source of truth for the held-activation check across all integrations.

---

## v3.6.7

### 🐛 Bug Fixes

- Fixed Approve All / Reject All buttons misalignment in Pending Deletions accordion headers — buttons are now outside the `accordion-button` element to avoid Bootstrap flexbox/chevron conflicts
- Jellyfin documentation fixes

---

## v3.6.6

### ✨ Release keep on season finale

- New rule flag: **Release Keep on Season Finale** (`release_keep_on_finale`)
- When the last episode of a season is watched and no next season exists in Sonarr with future or unscheduled episodes, episodes currently held in the keep window are released from keep protection
- If a grace period (`grace_watched`) is set on the rule, released episodes enter the grace countdown (timer starts from the finale watch); otherwise they are deleted immediately
- "No next season" = no episodes exist in a future season without a file and with a future or null air date — if any such episodes exist, the keep window is left unchanged
- Anchor-protected episodes (`always_have`, `keep_pilot`) are never released
- Fires only on the season finale (highest episode number in the season), not on mid-season watches
- Works independently of the `+` activation modifier system
- Checkbox added to Create Rule and Edit Rule forms below Keep Pilot

### 🎨 UI

- App version now displayed at the bottom of the sidebar (e.g. `v3.6.5`) — useful for users running the `latest` Docker tag

---

## v3.6.5

### ✨ Always Have expression modifiers (`+` and `-`)

Two independent modifier suffixes extend the `always_have` expression language.
Existing expressions without modifiers behave exactly as before.

| Expression | Behaviour |
|---|---|
| `s*e1` | Grab & permanently keep E1 of every season (unchanged) |
| `s*e1-` | Grab E1 of every season; follows grace/keep rules after watched |
| `s*e1+` | Grab E1 of every season; each season held until its E1 is watched |
| `s*e1+-` | Per-season gate + E1 removable after activation |
| `e1+` | Sequential: grab only current season's E1, advance on finale |
| `e1+-` | Sequential + removable |
| `s1e1+` | Activation on pilot only; full auto from S2 |
| `pilot+` | Alias for `e1+` |

- **`+` activation gate**: rule's get-count suppressed until the activation episode is watched; state is per-season, stored as `activation_seasons` in `config.json`
- **`-` removable**: activation episodes become subject to normal grace/keep rules after activation fires (rather than being permanent anchors)
- **Sequential mode** (`e1+`/`e1+-`): on season-finale watch, the next season's E1 is automatically grabbed and that season enters held state
- Series already in progress when a `+` rule is assigned are treated as active immediately (no retroactive hold)
- Ended series: sequential mode does not advance past the final season
- Expression validation added to Create Rule and Edit Rule forms with inline error display
- `get_count` now accepts 0 (keep-only mode)

### 🔄 Future season reconciliation (cleanup phase 0.5)

- During every scheduled cleanup run, Episeerr now scans all managed series for seasons where every episode is in the future (or has no air date yet) and none have been downloaded
- Such seasons are unmonitored — they were auto-monitored by Sonarr when announced but Episeerr should control them
- The rule's `always_have` expression is then re-applied: e.g. `s*e1+` will monitor E1 and set the season to held state
- Sequential mode (`e1+`) is skipped during reconciliation — those seasons are handled by the on-finale advance logic
- Seasons containing any past air date or any downloaded file are never touched
- Runs as Phase 0.5 in `run_unified_cleanup()`, between tag reconciliation and dormant cleanup

### 🐛 Fixes
- **Jellyfin**: watched episodes no longer appear in the "Ready to Watch" dashboard section — the calendar now supplements `watched.json` with a direct Jellyfin API query for played episodes, catching series that don't have Episeerr rules or whose watch events were missed

---

## v3.6.2

### 🎨 UI
- Dark theme applied consistently to Pending Deletions and Episeerr index pages — accordion, table, and alert-warning now use app CSS variables instead of Bootstrap light defaults

---

## v3.6.1

### 🔒 Deferred Sonarr add — nothing written until you confirm
- Searching within Episeerr no longer adds to Sonarr or Plex watchlist on click — Sonarr add and Plex watchlist update only happen after the user confirms rule/season selections
- Cancel at any point and nothing is touched

### 🗄️ Pending requests moved to SQLite
- Pending selection requests stored in `settings.db` instead of JSON files; auto-migrated on startup

### ⚡ Performance
- Config and Sonarr tag lookups cached in memory (30s / 60s); reduces API chatter on busy webhook paths
- Retry/backoff on all external API calls (3 retries, exponential backoff, covers 429/5xx)
- Eliminated N+1 Sonarr API calls in cleanup loops and drift detection

### 🏗️ Refactor
- Sonarr webhook handlers extracted to `webhooks.py` (~700 lines out of `episeerr.py`)
- Drift detection consolidated to a single canonical `reconcile_series_drift()` function

### 🐛 Fixes
- Sonarr webhook drift correction was running twice; second pass corrupted rule assignment
- Jellyfin/Emby: rule not passed to media_processor subprocess — drift corrections were lost
- Startup crash when `@app.before_request` decorator was left on the setup route
- Jellyseerr auto-delete removed — was firing before activity was saved, causing race conditions

### 📄 Docs
- README and in-app documentation updated to reflect the three add paths and correct delay profile scope

---

*For older versions, see [legacy changelog](CHANGELOG_OLD.md)*
