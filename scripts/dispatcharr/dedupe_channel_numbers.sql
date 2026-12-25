-- Keep every Dispatcharr channel number unique (run after each M3U refresh by integrations/dispatcharr.py).
-- Xadarr identifies channels by number (tvg-id = number), so two channels on one number made one
-- vanish on the TVs: "NFL 01: Packers vs. Bears" showed as "USA Soccer21" (Joe, 2026-12-25).
-- The old maintenance.sql numbering kept them unique until it was disabled on 2026-09-28.
-- Winner per number: Sports | NFL* groups, then the oldest channel. The rest move past the max.
BEGIN;
WITH ranked AS (
  SELECT c.id, c.channel_number,
         row_number() OVER (PARTITION BY c.channel_number
           ORDER BY (g.name ILIKE 'Sports | NFL%') DESC, c.created_at, c.id) AS rn
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE c.channel_number IS NOT NULL
), movers AS (
  SELECT id, row_number() OVER (ORDER BY channel_number, id) AS k FROM ranked WHERE rn > 1
), base AS (SELECT floor(max(channel_number)) AS m FROM dispatcharr_channels_channel)
UPDATE dispatcharr_channels_channel c SET channel_number = base.m + movers.k
FROM movers, base WHERE c.id = movers.id;
COMMIT;
