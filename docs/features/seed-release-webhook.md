# Seed-release webhook (episeerr#120)

**Status: experimental, dev-only.** This has not been tested against a real Transmission instance — only the episeerr side (the endpoint, the matching logic, reusing the existing approve path) has been verified. Please report back what you see, including anything that doesn't match this doc.

## What this is for

If your torrent client seeds directly from the same file Sonarr/episeerr manages (rather than a separate download folder that gets moved/hardlinked into your library), episeerr deleting that file on schedule can kill an active seed. Episeerr isn't going to build a Transmission/torrent-client integration — instead, it exposes a generic "this file is free now" endpoint that *your own* Transmission hook calls once it's actually done seeding. Episeerr never talks to Transmission directly; it only receives a signal, the same way it already does for Jellyfin/Plex/Tautulli webhooks.

## How it works

Nothing new to configure on episeerr's rule itself. The mechanism is just:

1. Turn on **dry_run** for the rule covering the show(s) you care about (either the rule's own `dry_run` checkbox, or the global dry-run setting). This is the existing setting — when an episode becomes eligible for deletion under a dry-run rule, it's queued in **Pending Deletions** instead of being deleted immediately, exactly as it already works today.
2. When you're ready to actually let an episode go (you've confirmed it's done seeding, or deregistered the torrent, or whatever your own process is), either:
   - Click **Approve** on it yourself in the Pending Deletions page (nothing new here), or
   - Have something automated call the new endpoint below, which does exactly the same thing a manual Approve click does.

There's no separate "held" state and no new rule setting — an episode queued by dry_run is a completely normal Pending Deletions entry either way. The webhook is just an extra way to approve it.

## The endpoint

```
POST /api/release-hold
Content-Type: application/json

{"path": "/exact/path/to/the/episode/file.mkv"}
```

- Unauthenticated, same trust model as episeerr's other webhook routes (Jellyfin/Plex/Tautulli/Dispatcharr) — meant for your own LAN, not the public internet.
- `path` must match **exactly** what's stored on the queued episode. Check the Pending Deletions page — each queued episode now shows its stored file path in small text under the title. Whatever your script sends has to match that string exactly (same filesystem path, as seen from wherever episeerr itself is running - usually the same as Sonarr's library path, which is what gets stored).
- If nothing matches, you get back `{"success": true, "matched": 0}` — not an error. A stale or duplicate ping is harmless.
- If something matches, it gets approved and deleted immediately (same as a manual click), and the response includes `deleted_count` and anything skipped because of shared-file protection (see below).

## Setting up Transmission's done-seeding hook

Transmission has a built-in hook for exactly this: `script-torrent-done-seeding` fires once a torrent has met its seed ratio/time limit and stopped seeding. You have to edit `settings.json` directly (Transmission needs to be stopped first - it overwrites this file on its own schedule while running):

```json
"script-torrent-done-seeding-enabled": true,
"script-torrent-done-seeding-filename": "/path/to/episeerr-release-hold.sh",
```

Then restart Transmission.

## The script

```bash
#!/bin/bash
# episeerr-release-hold.sh — Transmission script-torrent-done-seeding hook.
# Tells episeerr a file is free to delete now that seeding is done.

EPISEERR_URL="http://CHANGE-ME:5002"   # <-- your episeerr URL

[ -z "$TR_TORRENT_DIR" ] && exit 0
[ -z "$TR_TORRENT_NAME" ] && exit 0

TARGET="$TR_TORRENT_DIR/$TR_TORRENT_NAME"

send_release() {
    python3 - "$EPISEERR_URL" "$1" <<'PYEOF'
import sys, json, urllib.request
url, path = sys.argv[1], sys.argv[2]
data = json.dumps({"path": path}).encode()
req = urllib.request.Request(f"{url}/api/release-hold", data=data,
                              headers={"Content-Type": "application/json"})
try:
    urllib.request.urlopen(req, timeout=10)
except Exception:
    pass
PYEOF
}

if [ -f "$TARGET" ]; then
    # Single-file torrent
    send_release "$TARGET"
elif [ -d "$TARGET" ]; then
    # Multi-file torrent (e.g. a season pack) - release every file in it
    find "$TARGET" -type f -print0 | while IFS= read -r -d '' f; do
        send_release "$f"
    done
fi
```

Make it executable (`chmod +x episeerr-release-hold.sh`) and point Transmission at its real path.

## Verifying it's working

- Episeerr's logs will show `Release-hold webhook matched N episode(s) for path ...` when a call comes in and actually matches something.
- If you call the endpoint and get `matched: 0` but expected a hit, the most likely cause is a path mismatch - compare what your script built against exactly what's shown on the Pending Deletions page for that episode.

## The other related piece: shared-file protection

Independent of all of the above, episeerr now also checks whether a file it's about to delete is still referenced by another episode that isn't eligible yet (e.g. a double-episode release or season-pack import where two Sonarr episodes point at the same file). If so, it skips that file rather than deleting content a sibling episode still needs - you'll see this called out explicitly if it happens, both via the release-hold response and in the normal Pending Deletions approve flow.
