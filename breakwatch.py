#!/usr/bin/env python3
"""
Commercial-break watcher for one live channel (Xadarr "swap at commercials").

Run as its own process (not a gunicorn thread: the worker restarts every
~2000 requests). Reads the channel through Dispatcharr's proxy, so a channel
the TV is already watching shares its provider connection; only the other
channel of a pair costs one.

Detection: TV networks keep a small static logo ("bug") in a corner during the
show and drop it in commercials. One frame per second, edges of the four
corners; the logo is the set of edge pixels present in nearly every frame.
Prototyped 2026-12-17 on KABC/KCBS (OTA) and TBS (provider): clean breaks.

usage: breakwatch.py <stream_url> <state_file> <heartbeat_file> <mask_cache_file> <channel_key>
Writes {"state": "show"|"break"|"unknown", "since": epoch, ...} to state_file.
Exits when heartbeat_file is older than HEARTBEAT_TIMEOUT (TV stopped polling).
"""
import json
import os
import subprocess
import sys
import time

W, H = 640, 360
CW, CH = 150, 80
CORNERS = {"TL": (0, 0), "TR": (W - CW, 0), "BL": (0, H - CH), "BR": (W - CW, H - CH)}
EDGE = 40
WINDOW = 60             # seconds of history for learning
LEARN_SHOW = 0.85       # bit present in >= 85% of the window while the show is on
LEARN_FRESH = 50        # seconds of an unbroken new pattern to adopt it from scratch
                        # (25 adopted a FOX News ad's graphic when started mid-break, 2026-12-18)
CONFIRM_SHOW = 180      # a freshly learned logo is only cached once it has held this long...
MIN_MASK = 40           # bits; smaller is noise
ON_SCORE, OFF_SCORE = 0.5, 0.3
ON_SECS, OFF_SECS = 5, 4   # ON was 2: a commercial's corner graphic said "back" on TBS (2026-12-18)
RING_BUSY = 0.35   # edges around the logo: shows <= 0.22, a QR code in an ad 0.44+ (St. Jude, TBS, 2026-12-18)
SNAP_DIR = "/app/config/breakwatch_snaps"   # a frame per flip, to see what fooled it
SNAP_KEEP = 80
BREAKS_KEEP = 8         # whole breaks remembered per channel (Joe: learn break length as I watch)
BREAKS_ENOUGH = 5       # the background learner stops on a channel once it has this many
BREAK_MIN, BREAK_MAX = 30, 600
EARLY_FRAC = 0.5        # logo back before half the usual break...
EARLY_ON_SECS = 20      # ...must hold this long (QR codes, promos, end cards rarely do)
OVERDUE_FRAC, OVERDUE_PAD = 1.4, 30   # "should be back by now"
HEARTBEAT_TIMEOUT = 180
NO_LOGO_SECS = 420       # never found one: longer than any break + LEARN_FRESH -> tell the TV


def corner_bits(frame):
    """Edge bitmask (python int, CW*CH bits) per corner of a W*H gray frame."""
    out = {}
    for k, (x0, y0) in CORNERS.items():
        bits = 0
        pos = 0
        for y in range(y0, y0 + CH - 1):
            row = frame[y * W + x0: y * W + x0 + CW]
            nxt = frame[(y + 1) * W + x0: (y + 1) * W + x0 + CW]
            for x in range(CW - 1):
                a = row[x]
                if abs(row[x + 1] - a) + abs(nxt[x] - a) > EDGE:
                    bits |= 1 << (pos + x)
            pos += CW
        out[k] = bits
    return out


def persistent(history, corner, frac, last=None):
    frames = [h[corner] for h in (history[-last:] if last else history)]
    if not frames:
        return 0
    need = int(len(frames) * frac + 0.999)
    counts = {}
    for f in frames:
        b = f
        while b:
            low = b & -b
            i = low.bit_length() - 1
            counts[i] = counts.get(i, 0) + 1
            b ^= low
    mask = 0
    for i, c in counts.items():
        if c >= need:
            mask |= 1 << i
    return mask


def best_mask(history, frac, last=None):
    best = None
    for k in CORNERS:
        m = persistent(history, k, frac, last)
        if best is None or m.bit_count() > best[1].bit_count():
            best = (k, m)
    if best is None or best[1].bit_count() < MIN_MASK:
        return None
    return best


_ring_cache = {}


def ring_of(m):
    """Bits in the logo's bounding box (+6px) that aren't the logo: busy there = not the logo."""
    if m not in _ring_cache:
        idx = [i for i in range(CW * CH) if m >> i & 1]
        xs, ys = [i % CW for i in idx], [i // CW for i in idx]
        box = 0
        for y in range(max(0, min(ys) - 6), min(CH - 1, max(ys) + 6) + 1):
            for x in range(max(0, min(xs) - 6), min(CW - 1, max(xs) + 6) + 1):
                box |= 1 << (y * CW + x)
        _ring_cache.clear()
        _ring_cache[m] = box & ~m
    return _ring_cache[m]


def snapshot(frame, key, state, score):
    """Save the frame that flipped the state (PGM: opens in any viewer), keep the newest SNAP_KEEP."""
    try:
        os.makedirs(SNAP_DIR, exist_ok=True)
        safe = "".join(ch if ch.isalnum() else "_" for ch in key)[:40]
        name = time.strftime("%Y%m%d-%H%M%S") + f"_{safe}_{state}_{score:.2f}.pgm"
        with open(os.path.join(SNAP_DIR, name), "wb") as f:
            f.write(b"P5 %d %d 255\n" % (W, H) + frame)
        old = sorted(os.listdir(SNAP_DIR))
        for n in old[:-SNAP_KEEP]:
            os.remove(os.path.join(SNAP_DIR, n))
    except Exception:
        pass


def main():
    url, state_file, hb_file, cache_file, key = sys.argv[1:6]

    def load_cache():
        try:
            with open(cache_file) as f:
                return json.load(f)
        except Exception:
            return {}

    cached = load_cache().get(key)
    mask = (cached["corner"], int(cached["mask"], 16)) if cached and cached.get("mask") else None
    breaks = list((cached or {}).get("breaks") or [])
    typical = sorted(breaks)[len(breaks) // 2] if len(breaks) >= 3 else None
    break_whole = False     # saw this break begin (show -> break), so its length is real
    # ...or survived a break and come back. Until then a guess can't poison later sessions.
    confirmed = mask is not None
    shown_secs = 0
    state, since = "unknown", time.time()
    started = since
    no_logo = False
    overdue = False
    on_run = off_run = 0
    history = []
    last_learn = 0

    def write_state(extra=None):
        data = {"state": state, "since": since, "updated": time.time(), "pid": os.getpid(),
                "mask": mask[0] if mask else None, "maskBits": mask[1].bit_count() if mask else 0,
                "noLogo": no_logo, "overdue": overdue, "typical": typical}
        if extra:
            data.update(extra)
        tmp = state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, state_file)

    learn_only = bool(os.environ.get("BREAKWATCH_LEARN_ONLY"))   # background learner: stop once saved

    def write_cache(c):
        tmp = cache_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(c, f)
        os.replace(tmp, cache_file)

    def save_mask():
        c = load_cache()
        c[key] = {**c.get(key, {}), "corner": mask[0], "mask": format(mask[1], "x"), "at": time.time()}
        write_cache(c)

    def record_break(secs):
        nonlocal breaks, typical
        breaks = (breaks + [round(secs)])[-BREAKS_KEEP:]
        typical = sorted(breaks)[len(breaks) // 2] if len(breaks) >= 3 else None
        c = load_cache()
        c[key] = {**c.get(key, {}), "breaks": breaks}
        write_cache(c)

    write_state()
    proc = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-user_agent", "episeerr-breakwatch",
         "-skip_frame", "nokey",   # keyframes only (~every 2s): 3% of a core vs 45% decoding all 1080p
         "-i", url, "-an",
         "-vf", f"fps=1,scale={W}:{H},format=gray", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        stdout=subprocess.PIPE,
    )
    size = W * H
    try:
        while True:
            try:
                if time.time() - os.path.getmtime(hb_file) > HEARTBEAT_TIMEOUT:
                    break
            except OSError:
                break
            frame = proc.stdout.read(size)
            if len(frame) < size:
                write_state({"error": "stream ended"})
                break
            bits = corner_bits(frame)
            history.append(bits)
            if len(history) > WINDOW:
                history.pop(0)

            score = -1
            if mask:
                m = mask[1]
                score = (bits[mask[0]] & m).bit_count() / max(1, m.bit_count())
                ring = ring_of(m)
                if score >= ON_SCORE and (bits[mask[0]] & ring).bit_count() > RING_BUSY * max(1, ring.bit_count()):
                    score = (ON_SCORE + OFF_SCORE) / 2   # a busy patch (QR code) matching by chance: neither
                if score >= ON_SCORE:
                    on_run, off_run = on_run + 1, 0
                elif score < OFF_SCORE:
                    off_run, on_run = off_run + 1, 0
                need = ON_SECS
                if state == "break" and break_whole and typical and time.time() - since < EARLY_FRAC * typical:
                    need = EARLY_ON_SECS   # far shorter than this channel's breaks: make sure
                if state != "show" and on_run >= need:
                    if state == "break" and not confirmed:
                        confirmed = True   # went away and came back: that's the logo
                        save_mask()
                    if state == "break" and break_whole and BREAK_MIN <= time.time() - since <= BREAK_MAX:
                        record_break(time.time() - since)
                    state, since, overdue = "show", time.time(), False
                    snapshot(frame, key, state, score)
                elif state != "break" and off_run >= OFF_SECS:
                    break_whole = state == "show"
                    state, since = "break", time.time()
                    snapshot(frame, key, state, score)

            now = time.time()
            if state == "show":
                shown_secs += 1
                if not confirmed and shown_secs >= CONFIRM_SHOW:
                    confirmed = True
                    save_mask()
            if now - last_learn >= 10 and len(history) >= LEARN_FRESH:
                last_learn = now
                if state == "show" and len(history) >= WINDOW:
                    # Keep the logo current while the show is on (refines it, follows a re-brand).
                    cand = best_mask(history, LEARN_SHOW)
                    if cand and cand[0] == mask[0]:
                        mask = cand
                        if confirmed:
                            save_mask()
                elif state != "show":
                    # No logo yet, or a long break that may really be a new program with
                    # different graphics: an unbroken new pattern for LEARN_FRESH seconds.
                    # Commercials cut every 15-30s, so they rarely hold one that long.
                    cand = best_mask(history, 0.95, last=LEARN_FRESH)   # 95%: TBS's see-through logo flickers
                    long_off = mask is None or (state == "break" and now - since > 120)
                    if cand and long_off:
                        mask = cand
                        confirmed, shown_secs = False, 0
                        state, since, on_run, off_run = "show", now, 0, 0
                        overdue = break_whole = False
            no_logo = mask is None and now - started > NO_LOGO_SECS
            # Started mid-break, "since" is when we joined: the real break is longer, so this
            # only ever fires late, never early.
            if state == "break" and typical and now - since > OVERDUE_FRAC * typical + OVERDUE_PAD:
                overdue = True
            write_state()
            if learn_only and confirmed and len(breaks) >= BREAKS_ENOUGH:
                break
            if os.environ.get("BREAKWATCH_TRACE"):
                print(f"{state}{'!' if overdue else ''} {score:.2f} {mask[0] if mask else '-'}", file=sys.stderr, flush=True)
    finally:
        proc.kill()
        try:
            os.remove(state_file)
        except OSError:
            pass


if __name__ == "__main__":
    main()
