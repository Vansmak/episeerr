# Seed-release webhook (episeerr#120)

**Status: experimental, dev-only.** This has not been tested against a real Transmission instance — only the episeerr side (the endpoint, the matching logic, reusing the existing approve path) has been verified. Please report back what you see, including anything that doesn't match this doc.

## Is this for you?

Only if you specifically want "don't delete this until my torrent's done seeding, then delete it automatically once it is." If you're fine manually checking your torrent client yourself and clicking Approve in Pending Deletions whenever you're ready, you don't need anything on this page - turning on `dry_run` and approving manually already does that, and already existed before this.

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

**Test the endpoint by itself first, before involving Transmission at all** - this separates "does episeerr work" from "does Transmission actually call my script correctly," which matters because if the second part fails, nothing happens anywhere with zero error message. Grab the exact path shown under a queued episode on the Pending Deletions page and curl it directly:

```bash
curl -X POST http://YOUR-EPISEERR:5002/api/release-hold \
     -H 'Content-Type: application/json' \
     -d '{"path": "/exact/path/from/the/pending-deletions/page.mkv"}'
```

If that deletes the episode, the episeerr side is confirmed working and any further issue is on Transmission's end specifically - most likely:

- **Env var mismatch**: this script relies on `$TR_TORRENT_DIR`/`$TR_TORRENT_NAME`, which Transmission's own docs confirm for the regular "torrent done" hook, but doesn't officially document for the seeding-done hook specifically (other users report the same variables apply, but it's not guaranteed). If the script never seems to run at all, add a line like `echo "$(date) fired: dir=$TR_TORRENT_DIR name=$TR_TORRENT_NAME" >> /tmp/episeerr-hook.log` at the top temporarily to confirm what Transmission is actually passing it.
- **Settings got reset**: some Dockerized Transmission setups silently reset `settings.json` (including the script hook config) on container restart. If it worked once and then stopped, check `script-torrent-done-seeding-enabled`/`-filename` are still set after a restart.

Once connectivity is confirmed, episeerr's own logs will show `Release-hold webhook matched N episode(s) for path ...` whenever a real call comes in and matches something. A path mismatch (the most likely failure once Transmission is actually calling the script) shows up as `matched: 0` - compare what the script built against exactly what's shown on the Pending Deletions page.

## The other related piece: shared-file protection

Independent of all of the above, episeerr now also checks whether a file it's about to delete is still referenced by another episode that isn't eligible yet (e.g. a double-episode release or season-pack import where two Sonarr episodes point at the same file). If so, it skips that file rather than deleting content a sibling episode still needs - you'll see this called out explicitly if it happens, both via the release-hold response and in the normal Pending Deletions approve flow.
