-- =============================================================================
-- Dispatcharr Maintenance Script
-- =============================================================================
-- Covers:
--   3. Source group → target group mapping cleanup
--   6. Whitelist enforcement — delete auto_created not in approved tvg_id list
--   7. Foreign/junk name pattern cleanup
--   9. Stream merging — consolidate Titan+Direct into single channels,
--      stack OTA on LA locals
--   8. Channel numbering — runs last after all merges and deletes
--
-- Provider architecture (as of 2026-09-13):
--   Sanctum (XC, u.veiltheworld.com)   → Entertainment, Movies, News, Sports, Locals
--           Source prefix: US |    — 2 concurrent streams, paid to 2027-03-03; also the EPG source
--
--           u.veiltheworld.com is multi-homed: every resolver on this network (NextDNS,
--           Cloudflare, the router) currently returns 198.255.96.85, and that's the address
--           Dispatcharr actually connects to. In Sept 2026 that specific IP got network-blocked
--           (refused outright, not a timeout — an anti-abuse flag from running the Spice trial
--           against this same backend simultaneously, since resolved) for an extended period,
--           while a second real IP for the same domain — 216.227.189.197 — stayed reachable the
--           whole time. It surfaced only because the ISP's own DNS resolver happened to hand it
--           out instead of .85 (a routing/ECS quirk, unrelated to the block itself) — nothing
--           about the domain's actual DNS changed.
--
--           sanctum_failover_watchdog.sh (same directory, cron every 5 min) watches for exactly
--           this again: if .85 stops answering but .197 still does, it pins the hostname to .197
--           via a docker-compose override and recreates the dispatcharr container, then reverts
--           automatically once .85 recovers. See that script for the full mechanism.
--   HDHR    (OTA, 192.168.254.30)      → Favorites group; LA streams stacked manually
--
--   Mapping rules below still match both 'US | ' (Sanctum) and Spice's old prefix, since Spice
--   was byte-identical upstream to Sanctum (same 9,122 tvg_ids, same category names) and the two
--   were never distinguishable by group name - that's what made the shared rule set possible in
--   the first place. No rule surgery needed for Spice's retirement: deactivating its M3U account
--   in Dispatcharr (is_active = false) is enough - Part 9F already deletes dead stream links for
--   any inactive account on the next run.
--
--   Retired 2026-09-13 (trial ended; ran against the same backend/IP as paid Sanctum, which risked
--   the paid account being flagged as sharing/abuse when that IP got blocked by the provider):
--   Spice  (XC, 021.galaxypulse.link) Source prefix: US |    — same upstream as Sanctum
--
--   Retired 2026-08-31, rules kept so a rollback needs no edit here:
--   Titan  (XC, pxlsystems.cx → .st)  Source prefixes: USA |, Live Pay-Per View
--   Direct (XC, rj.super-direct.com)  Source prefix:   US:
--
--   Note: neither current provider has a US documentary category, so the Documentary target
--   group (301+) has no source and will be empty until one does.
--
-- Channel structure after merge:
--   Each network = one channel, all Titan+Direct streams stacked
--   LA locals: OTA first, then Titan, then Direct
--   Timezone locals: Titan only (variety)
--   PPV: hidden when no event (Event Channel Managarr plugin)
--
-- Guide blocks:
--   2/4/5/7/9/11     LA locals
--   2.1-11.x         Timezone locals (Denver .1, Chicago .2, NY .3, Miami .4)
--   101+             News
--   201+             Sports
--   301+             Documentary
--   401+             Entertainment
--   501+             Movies
--   601+             4K
--   900+             PPV
--
-- Safety: Only touches auto_created = true channels.
-- Usage:  docker exec -i dispatcharr psql -U postgres -d dispatcharr \
--             < /home/joe/config/dispatcharr/scripts/maintenance.sql
-- Idempotent — safe to run repeatedly after each provider sync.
-- =============================================================================

\echo '============================================================'
\echo ' Dispatcharr Maintenance'
\echo '============================================================'

-- ═══════════════════════════════════════════════════════════════════════════
-- PART 3: Source-group → target-group migration
-- Maps provider source groups to clean target groups after each sync.
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Part 3: Source-group → target-group migration ──'

WITH mapping AS (
  SELECT g_src.id AS src_id, g_tgt.id AS tgt_id
  FROM dispatcharr_channels_channelgroup g_src
  JOIN dispatcharr_channels_channelgroup g_tgt ON g_tgt.name =
    CASE
      -- Titan source groups → clean target groups
      WHEN g_src.name LIKE 'USA | Entertainment%'  THEN 'Entertainment'
      WHEN g_src.name LIKE 'USA | Movies%'          THEN 'Movies'
      WHEN g_src.name LIKE 'USA | News%'            THEN 'News'
      WHEN g_src.name LIKE 'USA | Sports%'          THEN 'Sports'
      WHEN g_src.name LIKE 'USA | Documentary%'     THEN 'Documentary'
      WHEN g_src.name LIKE 'USA | Local%'           THEN 'Locals'
      WHEN g_src.name LIKE '4K / UHD%'              THEN '4K'
      WHEN g_src.name LIKE 'Live Pay-Per View%'     THEN 'PPV'
      WHEN g_src.name LIKE 'PPV%'                   THEN 'PPV'
      -- Direct source groups → clean target groups
      WHEN g_src.name ILIKE 'US: Entertainment%'    THEN 'Entertainment'
      WHEN g_src.name ILIKE 'US: Movie%'            THEN 'Movies'
      WHEN g_src.name ILIKE 'US: News%'             THEN 'News'
      WHEN g_src.name ILIKE 'US: Sports%'           THEN 'Sports'
      WHEN g_src.name ILIKE 'US: Regional Sports%'  THEN 'Sports'
      WHEN g_src.name ILIKE 'US: Factual%'          THEN 'Documentary'
      WHEN g_src.name ILIKE 'US: LOCALS%'           THEN 'Locals'
      -- 'US | ' source groups → clean target groups. Originally covered both Sanctum and the
      -- now-retired Spice trial (same upstream, byte-identical XMLTV, same 9,122 tvg_ids), so
      -- this rule was never provider-specific to begin with - Sanctum alone still matches it
      -- fine now that Spice is gone. Part 9 Step A stacks matching streams per channel for
      -- failover. Note 'US | ' is distinct from Titan's 'USA | ' — the pattern can't collide,
      -- since the character after "US" is a space in one and 'A' in the other.
      WHEN g_src.name LIKE 'US | Entertainment%'    THEN 'Entertainment'
      WHEN g_src.name LIKE 'US | Movies%'           THEN 'Movies'
      WHEN g_src.name LIKE 'US | News%'             THEN 'News'
      WHEN g_src.name LIKE 'US | Sports%'           THEN 'Sports'
      WHEN g_src.name LIKE 'US | Local %'           THEN 'Locals'
      -- Deliberately NOT mapped: 'US | Low BW'. 117 of its tvg_ids also exist in the normal US
      -- groups (LBW: A&E vs A&E), so mapping it would let Step A stack a low-bandwidth copy into
      -- the real channel with no guarantee it sorts last — silently degrading picture quality.
      -- It stays in its source group, which Xadarr auto-hides as Tier 2 and can be unhidden.
      -- Also unmapped, matching the old Titan/Direct behaviour: Kids, Music, Religion, Peacock,
      -- Big Brother — Tier 2 event/extra groups rather than the curated lineup.
    END
  WHERE g_src.name LIKE 'USA |%'
     OR g_src.name ILIKE 'US:%'
     OR g_src.name LIKE 'US | %'
     OR g_src.name LIKE '4K / UHD%'
     OR g_src.name LIKE 'Live Pay-Per View%'
     OR g_src.name LIKE 'PPV%'
)
UPDATE dispatcharr_channels_channel c
SET channel_group_id = m.tgt_id
FROM mapping m
WHERE c.channel_group_id = m.src_id
  AND c.auto_created = true;

SELECT COUNT(*) AS part3_channels_in_target_groups
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name IN (
  'Entertainment','Movies','News','Sports','Documentary','Locals','4K','PPV'
)
AND c.auto_created = true;

-- ═══════════════════════════════════════════════════════════════════════════
-- PART 4: Xadarr group blacklist — delete all auto_created channels in
-- groups the user has marked "Remove" in Xadarr's group manager.
--
-- The blacklist file is written by the Xadarr TV app to:
--   /home/joe/config/xadarr-server/data/dispatcharr_blacklist.txt
-- (one raw M3U group name per line, as seen in Dispatcharr's group column)
--
-- For the file to be readable here, that host path must be volume-mounted
-- into the dispatcharr container, e.g.:
--   volumes:
--     - /home/joe/config/xadarr-server/data/dispatcharr_blacklist.txt:/blacklist.txt:ro
-- Then update the path in the \copy command below to match the mount point.
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Part 4: Xadarr group blacklist ──'

CREATE TEMP TABLE _group_blacklist (group_name text);

\copy _group_blacklist (group_name) FROM PROGRAM 'cat /blacklist.txt 2>/dev/null || true'

DELETE FROM dispatcharr_channels_channel c
USING dispatcharr_channels_channelgroup g, _group_blacklist bl
WHERE c.channel_group_id = g.id
  AND g.name = bl.group_name
  AND c.auto_created = true;

SELECT COUNT(*) AS part4_groups_in_blacklist FROM _group_blacklist;

DROP TABLE _group_blacklist;

-- ═══════════════════════════════════════════════════════════════════════════
-- PART 6: Whitelist enforcement
-- Deletes auto_created channels whose tvg_id is not approved.
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Part 6: Whitelist enforcement ──'

CREATE TEMP TABLE _approved_tvgids (tvg_id text);
INSERT INTO _approved_tvgids (tvg_id) VALUES
  -- 4K
  ('DirecTV4KLive2_106.us'),
  ('DirecTV4KLive_105.us'),
  ('ESPN4K.us'),
  ('FOX4K.us'),
  -- LA Locals
  ('ABCKABC.us'),
  ('CBSKCBS.us'),
  ('CWKTLA.us'),
  ('FOXKTTV.us'),
  ('NBCKNBC.us'),
  -- Denver Locals
  ('ABCKMGH.us'),
  ('CBSKCNC.us'),
  ('FOXKDVR.us'),
  ('NBCKUSA.us'),
  -- Chicago Locals
  ('ABCWLS.us'),
  ('CBSWBBM.us'),
  ('FOXWFLD.us'),
  ('NBCWMAQ.us'),
  -- New York Locals
  ('ABCWABC.us'),
  ('CBSWCBS.us'),
  ('CWWPIX.us'),
  ('FOXWNYW.us'),
  ('NBCWNBC.us'),
  -- Miami Locals
  ('ABCWPLG.us'),
  ('CBSWFOR.us'),
  ('FOXWSVN.us'),
  ('NBCWTVJ.us'),
  -- Other locals
  ('ABCKVUE.us'),
  ('ABCWAAY.us'),
  ('ABCWABMDT2.us'),
  ('ABCWEAR.us'),
  ('ABCWFTV.us'),
  ('ABCWJXX.us'),
  ('CBSKEYE.us'),
  ('CBSWHNT.us'),
  ('CBSWIAT.us'),
  ('CBSWJAX.us'),
  ('CBSWKMG.us'),
  ('CBSWKRG.us'),
  ('CBSWTSP.us'),
  ('CWWCWJ.us'),
  ('CWWKCF.us'),
  ('CWWTOG.us'),
  ('CWWTTO.us'),
  ('FOXKTBC.us'),
  ('FOXWALA.us'),
  ('FOXWBRC.us'),
  ('FOXWFOX.us'),
  ('FOXWOFL.us'),
  ('FOXWTVT.us'),
  ('FOXWZDX.us'),
  ('NBCKXAN.us'),
  ('NBCWAFF.us'),
  ('NBCWESH.us'),
  ('NBCWFLA.us'),
  ('NBCWPMI.us'),
  ('NBCWSFA.us'),
  ('NBCWTLV.us'),
  ('NBCWTVJ.us'),
  ('NBCWVTM.us'),
  -- News
  ('ABCNewsLive.us'),
  ('Accuweather.us'),
  ('BBCAmerica.us'),
  ('BBCWorldNews.us'),
  ('BlazeTV.us'),
  ('CNBC.us'),
  ('CNBCWorld.us'),
  ('CNN.us'),
  ('CNNinternational.us'),
  ('CSPAN.us'),
  ('FOXWeather.us'),
  ('FoxBusiness.us'),
  ('FoxNewsChannel.us'),
  ('FreeSpeechTV.us'),
  ('HLN.us'),
  ('LiveNOWfromFOX.us'),
  ('MSNOW.us'),
  ('NBCLX.us'),
  ('NewsNation.us'),
  ('Newsmax2.us'),
  ('NewsmaxTV.us'),
  ('OneAmericaNewsNetwork.us'),
  ('TheWeatherChannel.us'),
  -- Sports
  ('ESPN.us'),
  ('ESPN2.us'),
  ('FoxSports1.us'),
  ('FoxSports2.us'),
  ('NFLNetwork.us'),
  ('NHLNetwork.us'),
  ('SpectrumSportsNetLADodgers.us'),
  -- Documentary
  ('AmericanHeroesChannel.us'),
  ('AnimalPlanet.us'),
  ('AnimalPlanetPacific.us'),
  ('CuriousityStream.us'),
  ('DRCTV'),
  ('DestinationAmerica.us'),
  ('DiscoveryChannel.us'),
  ('DiscoveryChannelPacific.us'),
  ('DiscoveryFamilyChannel.us'),
  ('DiscoveryLifeChannel.us'),
  ('DiscoveryTurbo.us'),
  ('DogTV.us'),
  ('EarthxTV.us'),
  ('INFAST.us'),
  ('InvestigationDiscovery.us'),
  ('InvestigationDiscoveryPacific.us'),
  ('LoveNature.ca'),
  ('MilitaryHeroesByHistory.us'),
  ('MilitaryHistoryChannel.us'),
  ('NationalGeographic.us'),
  ('NationalGeographicPacific.us'),
  ('NationalGeographicWild.us'),
  ('OutdoorChannel.us'),
  ('OutsideTelevision.us'),
  ('RFDTV.us'),
  ('ScienceChannel.us'),
  ('SmithsonianNetwork.us'),
  ('TheCowboyChannel.us'),
  ('TravelChannel.us'),
  ('TheTravelChannelPacific.us'),
  ('Vice.us'),
  -- Entertainment
  ('50CentAction.us'),
  ('ALTER.us'),
  ('AMC.us'),
  ('AMCPacific.us'),
  ('AMCPlus.us'),
  ('AMCThrillers.us'),
  ('ASPiRE.us'),
  ('AWE.us'),
  ('AWEPlus.us'),
  ('AXSTV.us'),
  ('AXSTVNOW.us'),
  ('AandENetwork.us'),
  ('AandENetworkPacific.us'),
  ('AntennaTV.us'),
  ('AtHomewithFamilyHandyman.us'),
  ('BUZZR.us'),
  ('BounceTV.us'),
  ('Bravo.us'),
  ('BravoPacific.us'),
  ('CMT.us'),
  ('CMTPacific.us'),
  ('CartoonNetwork.us'),
  ('CarsTV.us'),
  ('CatchyComedy.us'),
  ('Charge!.us'),
  ('Choppertown.us'),
  ('CleoTV.us'),
  ('ComedyCentral.us'),
  ('ComedyCentralPacific.us'),
  ('ComedyDynamics.us'),
  ('Comet.us'),
  ('CookingChannel.us'),
  ('CourtTV.us'),
  ('CoziTV.us'),
  ('CrimeandInvestigationNetwork.us'),
  ('Dabl.us'),
  ('EEntertainmentTelevision.us'),
  ('EEntertainmentTelevisionPacific.us'),
  ('EbonyTV.us'),
  ('FETV.us'),
  ('FOXSOUL.us'),
  ('FX.us'),
  ('FXPacific.us'),
  ('FXX.us'),
  ('FXXPacific.us'),
  ('FYIChannel.us'),
  ('FYIPacific.us'),
  ('FailArmy.us'),
  ('Freeform.us'),
  ('FreeformPacific.us'),
  ('Fuse.us'),
  ('GameShowNetwork.us'),
  ('GameShowNetworkPacific.us'),
  ('GreatAmericanAdventures.us'),
  ('GreatAmericanFamily.us'),
  ('GreatEntertainmentTelevision.us'),
  ('Grit.us'),
  ('HGTV.us'),
  ('HGTVPacific.us'),
  ('HSN.us'),
  ('HSN2.us'),
  ('HallmarkChannel.us'),
  ('HallmarkChannelPacific.us'),
  ('HallmarkFamily.us'),
  ('HallmarkMystery.us'),
  ('HerSphere.us'),
  ('HeroesAndIconsKPRCDT3.us'),
  ('History.us'),
  ('HistoryChannelPacific.us'),
  ('IFC.us'),
  ('INSP.us'),
  ('IONPlus.us'),
  ('IonMystery.us'),
  ('IonTV.us'),
  ('JewelryTelevision.us'),
  ('JusticeCentral.us'),
  ('Laff.us'),
  ('Lifetime.us'),
  ('LifetimeMovieNetworkPacific.us'),
  ('LifetimeMoviesNetwork.us'),
  ('LifetimePacific.us'),
  ('LifetimeRealWomen.us'),
  ('Logo.us'),
  ('MTV.us'),
  ('MTV2.us'),
  ('MTV2Pacific.us'),
  ('MTVClassic.us'),
  ('MTVClassicPacific.us'),
  ('MTVLive.us'),
  ('MTVPacific.us'),
  ('MagnoliaNetwork.us'),
  ('MeTV+.us'),
  ('MeTV.us'),
  ('MOVIESPHERE.us'),
  ('Nosey.us'),
  ('OWN.us'),
  ('OWNPacific.us'),
  ('OvationTV.us'),
  ('OxygenPacific.us'),
  ('POP.us'),
  ('POPPacific.us'),
  ('POWERNATION.us'),
  ('ParamountNetwork.us'),
  ('ParamountNetworkPacific.us'),
  ('PixL.us'),
  ('PureFlixTV.us'),
  ('PursuitChannel.us'),
  ('QVC.us'),
  ('QVC2.us'),
  ('QVC3.us'),
  ('ReelzChannel.us'),
  ('Revolt.us'),
  ('Roar.us'),
  ('ShortsTV.us'),
  ('StartTV.us'),
  ('StoriesbyAMC.us'),
  ('SundanceTV.us'),
  ('Syfy.us'),
  ('SyfyPacific.us'),
  ('TBS.us'),
  ('TBSPacific.us'),
  ('TLC.us'),
  ('TLCPacific.us'),
  ('TNT.us'),
  ('TNTPacific.us'),
  ('TVLand.us'),
  ('TVLandPacific.us'),
  ('TVOne.us'),
  ('Tastemade.us'),
  ('TastemadeHome.us'),
  ('TastemadeTravel.us'),
  ('TheBobRossChannel.us'),
  ('TheDesignNetwork.us'),
  ('TheFilipinoChannel.us'),
  ('ThePetCollective.us'),
  ('TrueCrimeNetwork.us'),
  ('UP.us'),
  ('USANetwork.us'),
  ('USANetworkPacific.us'),
  ('VH1.us'),
  ('VH1Pacific.us'),
  ('VictoryChannel.us'),
  ('WAPAAmerica.us'),
  ('WeTV.us'),
  -- Movies
  ('CINEVAULTClassics.us'),
  ('CINEVAULTWesterns.us'),
  ('CineMAX.us'),
  ('CineMAXPacific.us'),
  ('CinemaxAction.us'),
  ('CinemaxClassics.us'),
  ('CinemaxHits.us'),
  ('Cinevault.us'),
  ('FLIX.us'),
  ('FlixPacific.us'),
  ('FXMovies.us'),
  ('HBO.us'),
  ('HBOComedy.us'),
  ('HBOComedyPacific.us'),
  ('HBODrama.us'),
  ('HBOHits.us'),
  ('HBOHitsPacific.us'),
  ('HBOMovies.us'),
  ('HBOMoviesPacific.us'),
  ('HBOPacific.us'),
  ('HDNetMovies.us'),
  ('IndiePlex.us'),
  ('MGM+.us'),
  ('MGM+DriveIn.us'),
  ('MGM+Hits.us'),
  ('MGM+Marquee.us'),
  ('MoviePlex.us'),
  ('Movies!.us'),
  ('Paramount+withShowtime.us'),
  ('Paramount+withShowtimePacific.us'),
  ('RetroPlex.us'),
  ('RetroPlexPacific.us'),
  ('ScreenPix.us'),
  ('ScreenPixAction.us'),
  ('ScreenPixVoices.us'),
  ('ScreenPixWesterns.us'),
  ('Showtime2.us'),
  ('Showtime2Pacific.us'),
  ('ShowtimeExtreme.us'),
  ('ShowtimeExtremePacific.us'),
  ('ShowtimeFamilyzone.us'),
  ('ShowtimeFamilyzonePacific.us'),
  ('ShowtimeNext.us'),
  ('ShowtimeShowcase.us'),
  ('ShowtimeShowcasePacific.us'),
  ('ShowtimeWomen.us'),
  ('SonyMovieChannel.us'),
  ('Starz.us'),
  ('StarzCinema.us'),
  ('StarzCinemaPacific.us'),
  ('StarzComedy.us'),
  ('StarzComedyPacific.us'),
  ('StarzEdge.us'),
  ('StarzEdgePacific.us'),
  ('StarzEncore.us'),
  ('StarzEncoreAction.us'),
  ('StarzEncoreBlack.us'),
  ('StarzEncoreClassic.us'),
  ('StarzEncoreClassicPacific.us'),
  ('StarzEncoreFamily.us'),
  ('StarzEncorePacific.us'),
  ('StarzEncoreSuspense.us'),
  ('StarzEncoreWesterns.us'),
  ('StarzInBlack.us'),
  ('StarzKids.us'),
  ('StarzKidsPacific.us'),
  ('StarzPacific.us'),
  ('StarzinBlackPacific.us'),
  ('TCMPacific.us'),
  ('TheMovieChannel.us'),
  ('TheMovieChannelExtra.us'),
  ('TheMovieChannelExtraWest.us'),
  ('TheMovieChannelWest.us'),
  ('NBAtv.us'),
  ('CBSSportsNetwork.us'),
  ('ACCNetwork.us'),
  ('BigTen.us'),
  ('SECNetwork.us'),
  ('MLBNetwork.us'),
  ('GolfChannel.us'),
  ('TennisChannel.us'),
  ('ESPNU.us'),
  ('ESPNEWS.us'),
  ('NBCWTHR.us'),
  ('ABCWRTV.us'),
  ('CBSWTTV.us'),
  ('FOXWXIN.us'),
  ('NewsKCAL.us');

-- PPV channels have no tvg_id — they are handled by name pattern, not whitelist
-- So we only delete channels WITH a tvg_id that isn't approved

CREATE TEMP TABLE _whitelist_violators AS
  SELECT c.id, c.name, c.tvg_id
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE c.auto_created = true
    AND c.tvg_id IS NOT NULL AND c.tvg_id <> ''
    AND LOWER(c.tvg_id) NOT IN (SELECT LOWER(tvg_id) FROM _approved_tvgids)
    -- Locals only. Everything else now takes whatever the providers carry.
    --
    -- The whitelist was inherited from a setup where the providers offered little more than the
    -- curated list. These providers carry far more, and pinning Entertainment/Movies/News/Sports
    -- to 336 hand-listed ids meant a channel could exist upstream but not in the lineup — which
    -- is how an evening got lost trying to add one local station. Taken whole they come to ~670
    -- channels rather than 471 — the raw group counts suggest more, but the two providers carry
    -- largely the same catalogue and merge by tvg_id. Favourites do the filtering from here.
    --
    -- Locals stays whitelisted because it does not degrade gracefully: the providers carry 1,082
    -- local stations from every US city against the ~56 wanted here. That's a directory, not a
    -- lineup. Part 6B enforces the narrower locals list; this clause keeps the two consistent.
    --
    -- Tier 2 event groups (MLB, NFL Game Pass, UFC, PPV, Peacock, Sky Sports) are untouched and
    -- always were — they're hidden in Xadarr until unhidden for an event.
    AND g.name = 'Locals';

SELECT COUNT(*) AS channels_not_in_whitelist FROM _whitelist_violators;

SELECT id, name, tvg_id AS deleted_tvg_id
FROM _whitelist_violators
ORDER BY tvg_id, id;

DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id IN (SELECT id FROM _whitelist_violators);
DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id IN (SELECT id FROM _whitelist_violators);
DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id IN (SELECT id FROM _whitelist_violators);

DELETE FROM dispatcharr_channels_channel
WHERE id IN (SELECT id FROM _whitelist_violators);

SELECT COUNT(*) AS part6_channels_deleted FROM _whitelist_violators;

-- ═══════════════════════════════════════════════════════════════════════════
-- PART 7: Name-pattern deletions for channels with no tvg_id
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Part 7: Name-pattern deletions ──'

CREATE TEMP TABLE _pattern_deletions AS
  SELECT
    c.id, c.name, c.tvg_id, c.epg_data_id,
    CASE
      WHEN c.name ~* '^(FR|BG|NL|CZ|PL|HK|CY|TH|RU|DE|AR|PT|IT|TR|AL|Alb|AT|CH|ES|FI|RO|MY|AU|Astro):'
           THEN 'foreign prefix'
      WHEN c.name ILIKE '%4K UHD%' AND c.epg_data_id IS NULL
           THEN '4K UHD no EPG'
      WHEN c.name ILIKE '%CineMania%'    THEN 'CineMania'
      WHEN c.name LIKE '%*%'             THEN 'asterisk in name'
      WHEN c.name ILIKE '%group-title=%' THEN 'malformed (group-title=)'
      WHEN c.name ILIKE 'LBW:%'          THEN 'LBW: low-bandwidth dupe'
      WHEN c.name ILIKE '%Latino%'       THEN 'Latino channel'
      WHEN c.name ILIKE '%24/7%'         THEN '24/7 loop channel'
    END AS reason
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE c.auto_created = true
    -- Never delete PPV channels
    AND g.name != 'PPV'
    AND (
      c.name ~* '^(FR|BG|NL|CZ|PL|HK|CY|TH|RU|DE|AR|PT|IT|TR|AL|Alb|AT|CH|ES|FI|RO|MY|AU|Astro):'
      OR (c.name ILIKE '%4K UHD%' AND c.epg_data_id IS NULL)
      OR c.name ILIKE '%CineMania%'
      OR c.name LIKE '%*%'
      OR c.name ILIKE '%group-title=%'
      OR c.name ILIKE 'LBW:%'
      OR c.name ILIKE '%Latino%'
      OR c.name ILIKE '%24/7%'
    );

\echo 'Part 7 — channels matched by reason:'
SELECT reason, COUNT(*) AS channel_count
FROM _pattern_deletions
GROUP BY reason ORDER BY reason;

SELECT COUNT(*) AS part7_total_to_delete FROM _pattern_deletions;

SELECT COUNT(*) AS manual_channels_accidentally_matched
FROM dispatcharr_channels_channel c
JOIN _pattern_deletions d ON d.id = c.id
WHERE c.auto_created = false;

DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id IN (SELECT id FROM _pattern_deletions);
DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id IN (SELECT id FROM _pattern_deletions);
DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id IN (SELECT id FROM _pattern_deletions);

DELETE FROM dispatcharr_channels_channel
WHERE id IN (SELECT id FROM _pattern_deletions);

SELECT COUNT(*) AS part7_channels_deleted FROM _pattern_deletions;

-- ── Part 7b: Strip leading "US: " provider prefix from channel names ───────
-- Direct-provider channel names all come through prefixed "US: <name>" (e.g.
-- "US: ESPN HD"). Purely cosmetic noise — nothing keys off the name field for
-- merging/whitelisting (all tvg_id-based) — but it crowds the Xadarr TV guide
-- (Joe, 2026-08-11: "channels long with... US:", wanted a tidy guide).

\echo ''
\echo '── Part 7b: Strip "US: " channel-name prefix ──'

UPDATE dispatcharr_channels_channel
SET name = regexp_replace(name, '^US:\s*', '')
WHERE name ~ '^US:\s*';

\echo 'Part 7b — US: prefix stripped.'

-- ── Part 7b2: Disambiguate channels whose names truncate identically ─────
-- The guide truncates long names, and the two Spectrum RSNs both render as
-- "Spectrum Sportsn…" — one carries the Dodgers, the other the Lakers, so picking the right one
-- was guesswork. Lead with the distinguishing word instead of the provider's shared prefix.
UPDATE dispatcharr_channels_channel
   SET name = 'Dodgers SportsNet LA'
 WHERE LOWER(tvg_id) = 'spectrumsportsnetladodgers.us' AND name <> 'Dodgers SportsNet LA';

UPDATE dispatcharr_channels_channel
   SET name = 'Lakers SportsNet'
 WHERE LOWER(tvg_id) = 'spectrumsportsnetlalakers.us' AND name <> 'Lakers SportsNet';

\echo 'Part 7b2 — ambiguous RSN names disambiguated.'

-- ═══════════════════════════════════════════════════════════════════════════
-- PART 9: Stream merging
--
-- Step A: Consolidate all channels with same tvg_id into one entry.
--         Move all streams to survivor, strip dupes, delete empties.
-- Step B: LA locals — merge Direct into Titan, stack OTA at order 0.
-- Step C: Timezone locals — Titan only, drop Direct, dedup.
-- Step D: Stack OTA streams on LA locals (hardcoded HDHR stream IDs).
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Part 9: Stream merging ──'

-- ── Step A: Consolidate Titan+Direct into single channel per tvg_id ───────

\echo 'Step A: consolidating all streams into single channel per tvg_id...'

CREATE TEMP TABLE _merge_groups AS
SELECT id FROM dispatcharr_channels_channelgroup
WHERE name IN (
  -- 4K and PPV included: without them a channel carried in both Sports and 4K (ESPN 4K UHD is
  -- in both, same tvg_id) stayed as two entries instead of one with stacked streams, which is
  -- what "I see dupes when they should be stacked failover" was.
  'News','Sports','Documentary','Entertainment','Movies','4K','PPV',
  'Direct - News','Direct - Sports','Direct - Factual','Direct - Entmt','Direct - Movies'
);

CREATE TEMP TABLE _survivors AS
SELECT LOWER(tvg_id) AS tvg_id_lower, MIN(id) AS survivor_id
FROM dispatcharr_channels_channel
WHERE auto_created = true
  AND tvg_id IS NOT NULL AND tvg_id != ''
  AND channel_group_id IN (SELECT id FROM _merge_groups)
GROUP BY LOWER(tvg_id);

-- Move unique streams from non-survivors to survivor
WITH to_move AS (
  SELECT cs.id AS stream_id, s.survivor_id AS target_channel_id
  FROM dispatcharr_channels_channel c
  JOIN _survivors s ON LOWER(c.tvg_id) = s.tvg_id_lower AND c.id != s.survivor_id
  JOIN dispatcharr_channels_channelstream cs ON cs.channel_id = c.id
  WHERE c.auto_created = true
    AND c.channel_group_id IN (SELECT id FROM _merge_groups)
    AND NOT EXISTS (
      SELECT 1 FROM dispatcharr_channels_channelstream
      WHERE channel_id = s.survivor_id AND stream_id = cs.stream_id
    )
)
UPDATE dispatcharr_channels_channelstream cs
SET channel_id = m.target_channel_id
FROM to_move m
WHERE cs.id = m.stream_id;

-- Strip remaining streams from non-survivors (already on survivor)
DELETE FROM dispatcharr_channels_channelstream
WHERE channel_id IN (
  SELECT c.id FROM dispatcharr_channels_channel c
  JOIN _survivors s ON LOWER(c.tvg_id) = s.tvg_id_lower AND c.id != s.survivor_id
  WHERE c.auto_created = true
    AND c.channel_group_id IN (SELECT id FROM _merge_groups)
);

-- Move survivors in Direct groups to correct Titan group
UPDATE dispatcharr_channels_channel c
SET channel_group_id = (
  SELECT id FROM dispatcharr_channels_channelgroup
  WHERE name = CASE
    WHEN (SELECT name FROM dispatcharr_channels_channelgroup WHERE id = c.channel_group_id) = 'Direct - News'    THEN 'News'
    WHEN (SELECT name FROM dispatcharr_channels_channelgroup WHERE id = c.channel_group_id) = 'Direct - Sports'  THEN 'Sports'
    WHEN (SELECT name FROM dispatcharr_channels_channelgroup WHERE id = c.channel_group_id) = 'Direct - Factual' THEN 'Documentary'
    WHEN (SELECT name FROM dispatcharr_channels_channelgroup WHERE id = c.channel_group_id) = 'Direct - Entmt'   THEN 'Entertainment'
    WHEN (SELECT name FROM dispatcharr_channels_channelgroup WHERE id = c.channel_group_id) = 'Direct - Movies'  THEN 'Movies'
  END
)
WHERE c.auto_created = true
  AND c.channel_group_id IN (
    SELECT id FROM dispatcharr_channels_channelgroup
    WHERE name IN ('Direct - News','Direct - Sports','Direct - Factual','Direct - Entmt','Direct - Movies')
  )
  AND c.id IN (SELECT survivor_id FROM _survivors);

-- Delete now-streamless duplicate channels
DO $$
DECLARE _dead int[];
BEGIN
  SELECT ARRAY(
    SELECT id FROM dispatcharr_channels_channel
    WHERE auto_created = true
      AND channel_group_id IN (SELECT id FROM _merge_groups)
      AND id NOT IN (SELECT DISTINCT channel_id FROM dispatcharr_channels_channelstream)
  ) INTO _dead;
  DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channel                 WHERE id         = ANY(_dead);
END $$;

-- Renumber stream order per channel: Titan (m3u_account_id 11) first, then
-- Direct (13), then anything else. Fixes order collisions left by the merge
-- above — moved-in streams keep whatever order they had on their original
-- single-provider channel (almost always 0), so a merged channel could end
-- up with two+ streams tied at order=0 and no defined failover priority.
--
-- Within a provider tier, break ties by ascending ffmpeg_output_bitrate
-- (from stream_stats, populated once Dispatcharr has probed the stream)
-- instead of raw import order. Found via Fox News: two Titan variants
-- stacked, and cs.id ordering happened to put the 1080p/~4.96Mbps variant
-- at order 0 ahead of the 720p/~3.4Mbps one — 40%+ higher bitrate than
-- everything else in the stack, a very plausible buffering/freeze cause
-- since Dispatcharr only fails over on a hard stream error, not on
-- buffering. Same "2+ Titan variants, arbitrary order" pattern hit ESPN,
-- ESPN2, Fox Business, Fox Sports 1/2, Fox Weather, Nat Geo Wild, and
-- others. Streams not yet probed sort NULL LAST, so unprobed pairs keep
-- today's ordering rather than guessing.
WITH ranked AS (
  SELECT cs.id,
    ROW_NUMBER() OVER (
      PARTITION BY cs.channel_id
      ORDER BY
        CASE s.m3u_account_id WHEN 11 THEN 0 WHEN 13 THEN 1 ELSE 2 END,
        (s.stream_stats->>'ffmpeg_output_bitrate')::numeric NULLS LAST,
        cs."order", cs.id
    ) - 1 AS new_order
  FROM dispatcharr_channels_channelstream cs
  JOIN dispatcharr_channels_stream s ON s.id = cs.stream_id
  WHERE cs.channel_id IN (
    SELECT id FROM dispatcharr_channels_channel
    WHERE auto_created = true AND channel_group_id IN (SELECT id FROM _merge_groups)
  )
)
UPDATE dispatcharr_channels_channelstream cs
SET "order" = r.new_order
FROM ranked r
WHERE cs.id = r.id;

SELECT COUNT(*) AS part9a_channels_after_consolidation
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name IN ('News','Sports','Documentary','Entertainment','Movies')
AND c.auto_created = true;

-- ── Step B: LA locals — Direct into Titan ────────────────────────────────

\echo 'Step B: merging LA local streams...'

CREATE TEMP TABLE _la_tvgids (tvg_id text);
INSERT INTO _la_tvgids VALUES
  ('CBSKCBS.us'),('NBCKNBC.us'),('CWKTLA.us'),
  ('ABCKABC.us'),('FOXKTTV.us');

-- Pick survivor (min id) per LA tvg_id across Locals and Direct-Locals
CREATE TEMP TABLE _la_survivors AS
SELECT LOWER(la.tvg_id) AS tvg_id_lower, MIN(c.id) AS survivor_id
FROM _la_tvgids la
JOIN dispatcharr_channels_channel c ON LOWER(c.tvg_id) = LOWER(la.tvg_id)
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name IN ('Locals','Direct - Locals') AND c.auto_created = true
GROUP BY LOWER(la.tvg_id);

-- Move streams from non-survivors to survivor
WITH to_move AS (
  SELECT cs.id AS stream_id, s.survivor_id AS target_channel_id
  FROM dispatcharr_channels_channel c
  JOIN _la_survivors s ON LOWER(c.tvg_id) = s.tvg_id_lower AND c.id != s.survivor_id
  JOIN dispatcharr_channels_channelstream cs ON cs.channel_id = c.id
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name IN ('Locals','Direct - Locals') AND c.auto_created = true
    AND NOT EXISTS (
      SELECT 1 FROM dispatcharr_channels_channelstream
      WHERE channel_id = s.survivor_id AND stream_id = cs.stream_id
    )
)
UPDATE dispatcharr_channels_channelstream cs
SET channel_id = m.target_channel_id
FROM to_move m
WHERE cs.id = m.stream_id;

-- Ensure each survivor lands in Locals (in case it started in Direct-Locals)
UPDATE dispatcharr_channels_channel
SET channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals')
WHERE id IN (SELECT survivor_id FROM _la_survivors)
  AND channel_group_id != (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

-- Force-remove all channelstream entries from non-survivors, then delete them
DO $$
DECLARE _dead int[];
BEGIN
  SELECT ARRAY(
    SELECT c.id FROM dispatcharr_channels_channel c
    JOIN _la_survivors s ON LOWER(c.tvg_id) = s.tvg_id_lower AND c.id != s.survivor_id
    JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
    WHERE g.name IN ('Locals','Direct - Locals') AND c.auto_created = true
  ) INTO _dead;
  DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channel                 WHERE id         = ANY(_dead);
END $$;

\echo 'LA locals merged.'

-- ── Step C: Timezone locals — Titan only, drop Direct, dedup ─────────────

\echo 'Step C: cleaning timezone locals...'

CREATE TEMP TABLE _tz_tvgids (tvg_id text);
INSERT INTO _tz_tvgids VALUES
  ('CBSKCNC.us'),('NBCKUSA.us'),('ABCKMGH.us'),('FOXKDVR.us'),
  ('CBSWBBM.us'),('NBCWMAQ.us'),('ABCWLS.us'),('FOXWFLD.us'),
  ('CBSWCBS.us'),('NBCWNBC.us'),('ABCWABC.us'),('FOXWNYW.us'),('CWWPIX.us'),
  ('CBSWFOR.us'),('NBCWTVJ.us'),('ABCWPLG.us'),('FOXWSVN.us');

DELETE FROM dispatcharr_channels_channelstream
WHERE channel_id IN (
  SELECT c.id FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name IN ('Direct - Locals','Locals')
    AND LOWER(c.tvg_id) IN (SELECT LOWER(tvg_id) FROM _tz_tvgids)
    AND c.auto_created = true
    AND c.id NOT IN (
      SELECT MIN(id) FROM dispatcharr_channels_channel
      WHERE auto_created = true
        AND channel_group_id IN (
          SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals'
        )
        AND LOWER(tvg_id) IN (SELECT LOWER(tvg_id) FROM _tz_tvgids)
      GROUP BY tvg_id
    )
);

DO $$
DECLARE _dead int[];
BEGIN
  SELECT ARRAY(
    SELECT c.id FROM dispatcharr_channels_channel c
    JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
    WHERE g.name IN ('Locals','Direct - Locals')
      AND LOWER(c.tvg_id) IN (SELECT LOWER(tvg_id) FROM _tz_tvgids)
      AND c.auto_created = true
      AND c.id NOT IN (
        SELECT MIN(id) FROM dispatcharr_channels_channel
        WHERE auto_created = true
          AND channel_group_id IN (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals')
          AND LOWER(tvg_id) IN (SELECT LOWER(tvg_id) FROM _tz_tvgids)
        GROUP BY tvg_id
      )
  ) INTO _dead;
  DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channel                 WHERE id         = ANY(_dead);
END $$;

-- Drop any remaining Direct - Locals
DO $$
DECLARE _dead int[];
BEGIN
  SELECT ARRAY(
    SELECT c.id FROM dispatcharr_channels_channel c
    JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
    WHERE g.name = 'Direct - Locals' AND c.auto_created = true
  ) INTO _dead;
  DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channel                 WHERE id         = ANY(_dead);
END $$;

SELECT COUNT(*) AS part9_remaining_direct_channels
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name LIKE 'Direct -%' AND c.auto_created = true;

-- ── Step D: Stack OTA streams under LA Titan channels ────────────────────
-- OTA stream IDs are fixed HDHR streams:
--   183985=KCBS-HD (2.1), 183989=NBC4-LA (4.1), 183993=KTLADT (5.1),
--   183999=KABC DT (7.1), 184009=KTTV-DT (11.1), 184003=KCAL-DT (9.1)
--
-- Use the ATSC 1.0 feeds (x.1), NOT the NextGen/ATSC 3.0 ones in the 10x.1 range. Sept 2026:
-- channel 4 was pinned to 184151 "104.1 KNBC NX", which is DRM-flagged in the HDHR lineup — the
-- tuner answers third-party clients with HTTP 503 on those, so every tune burned three retries
-- and silently fell through to Sanctum. It looked like OTA priority was broken; it was never
-- reaching OTA at all. 184152 "105.1 KTLA HD" was the same ATSC 3.0 range (undrmed, but no
-- reason to prefer it). Check `curl http://192.168.254.30/lineup.json` for the DRM flag before
-- pinning any new stream id here.

\echo 'Step D: stacking OTA streams on LA locals...'

WITH ota_map (tvg_id, stream_id) AS (
  VALUES
    ('CBSKCBS.us', 183985),
    ('NBCKNBC.us', 183989),
    ('CWKTLA.us',  183993),
    ('ABCKABC.us', 183999),
    ('FOXKTTV.us', 184009),
    ('NewsKCAL.us', 184003)
),
la_channels AS (
  SELECT c.id AS channel_id, o.stream_id
  FROM ota_map o
  JOIN dispatcharr_channels_channel c ON LOWER(c.tvg_id) = LOWER(o.tvg_id)
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'Locals'
    AND c.auto_created = true
)
UPDATE dispatcharr_channels_channelstream cs
SET "order" = "order" + 1
FROM la_channels lc
WHERE cs.channel_id = lc.channel_id
  AND NOT EXISTS (
    SELECT 1 FROM dispatcharr_channels_channelstream
    WHERE channel_id = lc.channel_id
      AND stream_id = lc.stream_id
      AND "order" = 0
  );

INSERT INTO dispatcharr_channels_channelstream (channel_id, stream_id, "order")
SELECT lc.channel_id, lc.stream_id, 0
FROM (
  SELECT c.id AS channel_id, o.stream_id
  FROM (VALUES
    ('CBSKCBS.us', 183985),
    ('NBCKNBC.us', 183989),
    ('CWKTLA.us',  183993),
    ('ABCKABC.us', 183999),
    ('FOXKTTV.us', 184009),
    ('NewsKCAL.us', 184003)
  ) AS o(tvg_id, stream_id)
  JOIN dispatcharr_channels_channel c ON LOWER(c.tvg_id) = LOWER(o.tvg_id)
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'Locals'
    AND c.auto_created = true
) lc
WHERE NOT EXISTS (
  SELECT 1 FROM dispatcharr_channels_channelstream
  WHERE channel_id = lc.channel_id AND stream_id = lc.stream_id
);

SELECT COUNT(*) AS part9d_ota_streams_verified;

-- ── Step E: Consolidate Tier 2 event channels ────────────────────────────
-- Same idea as Step A, but for the hidden event groups (MLB, NFL Game Pass, UFC, Peacock,
-- Paramount+, DAZN, MAX Sports, Sky Sports) — every provider carrying an event produces its own
-- copy of it, so without this you unhide a group for a game and see each channel listed twice.
--
-- Two differences from Step A. It merges *within* each group rather than across a fixed set, so
-- unrelated groups can't bleed into each other. And it falls back to matching on name where a
-- channel has no tvg_id, which Step A can't do — plenty of event channels ("LIVE EVENT 03 - NO
-- EVENT", DAZN, UFC) carry no id at all, and those are exactly the ones that duplicate.
--
-- Documented as existing since the Titan era but never actually implemented; it only started
-- mattering when a second provider covering the same events was added.

\echo ''
\echo '── Part 9 Step E: Tier 2 event-channel consolidation ──'

CREATE TEMP TABLE _t2_groups AS
SELECT id FROM dispatcharr_channels_channelgroup
WHERE name NOT IN ('Entertainment','Movies','News','Sports','Documentary','Locals','4K','PPV');

-- Survivor per (group, identity); identity is the tvg_id when present, else the name.
CREATE TEMP TABLE _t2_survivors AS
SELECT channel_group_id,
       COALESCE(NULLIF(LOWER(tvg_id), ''), LOWER(name)) AS ident,
       MIN(id) AS survivor_id
FROM dispatcharr_channels_channel
WHERE auto_created = true
  AND channel_group_id IN (SELECT id FROM _t2_groups)
GROUP BY channel_group_id, COALESCE(NULLIF(LOWER(tvg_id), ''), LOWER(name))
HAVING COUNT(*) > 1;

CREATE TEMP TABLE _t2_losers AS
SELECT c.id, s.survivor_id
FROM dispatcharr_channels_channel c
JOIN _t2_survivors s
  ON s.channel_group_id = c.channel_group_id
 AND s.ident = COALESCE(NULLIF(LOWER(c.tvg_id), ''), LOWER(c.name))
WHERE c.auto_created = true AND c.id <> s.survivor_id;

SELECT COUNT(*) AS part9e_duplicate_channels FROM _t2_losers;

-- Hand each loser's streams to the survivor so the merged channel keeps every provider's copy as
-- a failover option, skipping any the survivor already has.
UPDATE dispatcharr_channels_channelstream cs
   SET channel_id = l.survivor_id
  FROM _t2_losers l
 WHERE cs.channel_id = l.id
   AND NOT EXISTS (
     SELECT 1 FROM dispatcharr_channels_channelstream x
     WHERE x.channel_id = l.survivor_id AND x.stream_id = cs.stream_id
   );

DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id IN (SELECT id FROM _t2_losers);
DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id IN (SELECT id FROM _t2_losers);
DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id IN (SELECT id FROM _t2_losers);
DELETE FROM dispatcharr_channels_channel                 WHERE id IN (SELECT id FROM _t2_losers);

\echo 'Step E — Tier 2 duplicates consolidated.'

-- ── Step F: Drop dead streams, then order the rest best-quality-first ─────
-- Failover only helps if the *working* stream is tried first. After a provider swap the retired
-- provider's streams were still sitting at order 0 on 514 channel links, so every channel change
-- opened a dead stream, waited for it to fail, and only then fell over — slow zapping that looks
-- like the channel is broken.
--
-- Ordering, low number first:
--   0  OTA (HDHR) — a local tuner beats any IPTV copy, and Step D already pins these
--   1  FHD / 1080
--   2  HD / 720
--   3  unmarked (most streams; provider doesn't always label quality)
--   4  4K / UHD / 2160 (after any HD copy: 4K HEVC stalls on tune; 4K channels 601+ keep it)
--   5  SD / Low / LBW — last resort, never in front of something better
-- Ties break on the account's own `priority` column, so preferring one provider is a one-field
-- change in the UI rather than an edit here.

\echo ''
\echo '── Part 9 Step F: dead-stream removal + quality ordering ──'

-- 1. Detach anything belonging to a provider that's switched off. These can never play; leaving
--    them only adds a timeout to every tune. Re-enabling the account and re-syncing restores them.
CREATE TEMP TABLE _dead_links AS
SELECT cs.id
FROM dispatcharr_channels_channelstream cs
JOIN dispatcharr_channels_stream s ON s.id = cs.stream_id
JOIN m3u_m3uaccount a ON a.id = s.m3u_account_id
WHERE NOT a.is_active;

SELECT COUNT(*) AS part9f_dead_stream_links_removed FROM _dead_links;

DELETE FROM dispatcharr_channels_channelstream WHERE id IN (SELECT id FROM _dead_links);

-- 1b. Re-attach orphaned streams. Dispatcharr's auto-sync rebuilds a group's channels when an
--     account refreshes, and the rebuilt channel only carries streams from the account that
--     rebuilt it — every other provider's copy is left dangling, unattached to anything. After
--     re-enabling two providers this stripped Spice and Sanctum off channels they had been
--     serving, leaving 450 of 653 Tier 1 channels on a single stream with no failover at all,
--     while their streams sat orphaned in the table.
--
--     Matching is on tvg_id, the same key Step A merges on. Low-BW variants are excluded: they
--     share the real channel's tvg_id, and while Step F would order them last, there's no reason
--     to graft a degraded copy onto a channel that already has good sources.
INSERT INTO dispatcharr_channels_channelstream (channel_id, stream_id, "order")
SELECT c.id, s.id, 999
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_stream s
  ON s.tvg_id IS NOT NULL AND LOWER(s.tvg_id) = LOWER(c.tvg_id)
JOIN m3u_m3uaccount a ON a.id = s.m3u_account_id AND a.is_active
LEFT JOIN dispatcharr_channels_channelgroup sg ON sg.id = s.channel_group_id
WHERE c.tvg_id IS NOT NULL AND c.tvg_id <> ''
  AND COALESCE(sg.name, '') NOT ILIKE '%Low BW%'
  AND NOT EXISTS (
    SELECT 1 FROM dispatcharr_channels_channelstream cs
    WHERE cs.channel_id = c.id AND cs.stream_id = s.id
  );

-- 2. Renumber what's left, best first, per channel.
WITH ranked AS (
  SELECT cs.id,
         ROW_NUMBER() OVER (
           PARTITION BY cs.channel_id
           ORDER BY
             -- OTA first: a local tuner beats any IPTV copy. Step D already pins these.
             CASE WHEN a.name = 'HDHR' THEN 0 ELSE 1 END,
             -- Low-bandwidth copies go behind every full-quality copy from any provider (Joe,
             -- 2026-11-30): a degraded stream from the preferred provider shouldn't beat a good
             -- one from the backup provider.
             CASE WHEN s.name ~* '(^|[^a-z])(sd|low)([^a-z]|$)|lbw|low bw' THEN 1 ELSE 0 END,
             -- Then the account's own priority, which outranks the name-based quality guess
             -- below. Providers label inconsistently — one tags 234 streams "FHD" while the
             -- other leaves 1,259 untagged — so ranking on labels alone made the more talkative
             -- provider the default on 43% of channels for reasons that may be purely cosmetic
             -- and can't be verified from the catalogue. An explicit preference is honest about
             -- what it's doing; set `priority` on the account to change it, no script edit.
             a.priority DESC,
             -- Within one provider the labels are self-consistent, so they're still useful here.
             CASE
               -- 1080 ahead of 4K (Joe, 2026-11-30): the 4K HEVC copy of ESPN ran at 0.9x and
               -- stalled every tune for the 5 s buffering timeout before failover kicked in.
               -- The dedicated 4K channels (601+) still carry the 4K streams.
               WHEN s.name ~* '(^|[^a-z])(sd|low)([^a-z]|$)|lbw|low bw'    THEN 5
               WHEN s.name ~* '(fhd|1080)'                                 THEN 1
               WHEN s.name ~* '(4k|uhd|2160)'                              THEN 4
               WHEN s.name ~* '(^|[^a-z])hd([^a-z]|$)|720'                 THEN 2
               ELSE 3
             END,
             cs.id
         ) - 1 AS new_order
  FROM dispatcharr_channels_channelstream cs
  JOIN dispatcharr_channels_stream s ON s.id = cs.stream_id
  JOIN m3u_m3uaccount a ON a.id = s.m3u_account_id
)
UPDATE dispatcharr_channels_channelstream cs
   SET "order" = r.new_order
  FROM ranked r
 WHERE cs.id = r.id AND cs."order" IS DISTINCT FROM r.new_order;

-- 3. Remove channels that no live provider can serve any more. Dropping a provider's streams in
--    step 1 leaves its channels behind as empty husks — they still list in the guide and still
--    look tunable, they just fail. Switching providers used to strand hundreds of these (458 in
--    the Tier 2 event groups alone), and clearing them by hand every time isn't a plan.
--
--    auto_created only, so hand-built channels are never touched; and since these are recreated
--    from the M3U on sync, re-enabling a provider brings its channels straight back.
-- Two strikes, not one. A channel is only removed once it has been streamless on two
-- consecutive runs, because a single run can catch it mid-sync: Dispatcharr detaches and
-- reattaches streams while an account refreshes, so a run that lands in that window sees
-- hundreds of perfectly good channels as empty. Deleting on the first sighting did exactly
-- that — it wiped ~200 live channels when maintenance was run during a sync, and every
-- delete/recreate cycle hands the channel a new UUID, which invalidates whatever the TV and
-- phone have cached and leaves them tuning to a dead id until they reload the playlist.
CREATE TABLE IF NOT EXISTS dispatcharr_maint_streamless (
  channel_id bigint PRIMARY KEY,
  first_seen timestamptz NOT NULL DEFAULT now()
);

CREATE TEMP TABLE _streamless_now AS
SELECT c.id
FROM dispatcharr_channels_channel c
LEFT JOIN dispatcharr_channels_channelstream cs ON cs.channel_id = c.id
LEFT JOIN dispatcharr_channels_stream s ON s.id = cs.stream_id
LEFT JOIN m3u_m3uaccount a ON a.id = s.m3u_account_id
WHERE c.auto_created = true
GROUP BY c.id
HAVING COUNT(*) FILTER (WHERE a.is_active) = 0;

-- Anything that came back gets its strike cleared.
DELETE FROM dispatcharr_maint_streamless
 WHERE channel_id NOT IN (SELECT id FROM _streamless_now);

-- Delete only what was already streamless on the previous run.
CREATE TEMP TABLE _empty_channels AS
SELECT n.id FROM _streamless_now n
JOIN dispatcharr_maint_streamless p ON p.channel_id = n.id;

-- Everything else streamless this run is a first strike; it gets another chance next time.
INSERT INTO dispatcharr_maint_streamless (channel_id)
SELECT id FROM _streamless_now
ON CONFLICT (channel_id) DO NOTHING;

SELECT (SELECT COUNT(*) FROM _streamless_now)  AS part9f_streamless_this_run,
       (SELECT COUNT(*) FROM _empty_channels)  AS part9f_unplayable_channels_removed;

DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id IN (SELECT id FROM _empty_channels);
DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id IN (SELECT id FROM _empty_channels);
DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id IN (SELECT id FROM _empty_channels);
DELETE FROM dispatcharr_channels_channel                 WHERE id IN (SELECT id FROM _empty_channels);
DELETE FROM dispatcharr_maint_streamless                WHERE channel_id IN (SELECT id FROM _empty_channels);

\echo 'Step F — dead streams dropped, empty channels removed, remaining ordered best-first.'

-- ── Part 7c: Point each channel at the best EPG source ───────────────────
-- Channels bind to one epg_epgdata row, and whichever source got matched first wins — which is
-- not necessarily the one carrying real listings. The LA locals sat on a feed holding 8-11 mostly
-- past programmes while another active source had 58-64 upcoming for the same tvg_id, so the guide
-- looked empty on exactly the channels watched most.
--
-- Re-links by tvg_id to whichever *active* source has the most future programmes. Ties break on
-- source priority. Channels whose current link is already the best are left alone.
\echo ''
\echo '── Part 7c: EPG source selection ──'

WITH ranked AS (
  SELECT e.id AS epg_id,
         LOWER(e.tvg_id) AS tvg_id,
         ROW_NUMBER() OVER (
           PARTITION BY LOWER(e.tvg_id)
           ORDER BY COUNT(p.id) FILTER (WHERE p.end_time > now()) DESC, src.priority DESC, e.id
         ) AS rn
  FROM epg_epgdata e
  JOIN epg_epgsource src ON src.id = e.epg_source_id AND src.is_active
  LEFT JOIN epg_programdata p ON p.epg_id = e.id
  WHERE e.tvg_id IS NOT NULL AND e.tvg_id <> ''
  GROUP BY e.id, e.tvg_id, src.priority
)
UPDATE dispatcharr_channels_channel c
   SET epg_data_id = r.epg_id
  FROM ranked r
 WHERE r.rn = 1
   AND c.tvg_id IS NOT NULL AND c.tvg_id <> ''
   AND LOWER(c.tvg_id) = r.tvg_id
   AND c.epg_data_id IS DISTINCT FROM r.epg_id;

SELECT COUNT(*) AS part7c_channels_with_upcoming_guide
FROM dispatcharr_channels_channel c
WHERE EXISTS (SELECT 1 FROM epg_programdata p WHERE p.epg_id = c.epg_data_id AND p.end_time > now());

\echo 'Part 7c — channels re-pointed at the best available EPG source.'

-- ═══════════════════════════════════════════════════════════════════════════
-- PART 8: Channel numbering
-- Runs last — after all merges and deletes.
--
-- Block layout. Each group must fit inside its block or it silently overruns the next one and two
-- channels end up sharing a number, where one masks the other in the guide — that's how Fox News
-- "disappeared" behind a Sky Sports feed on 112, and how the Cowboy Channel landed on SportsNet
-- LA. Check `part8b_colliding_numbers_remaining` after changing anything here.
--
--     2-11    Locals    LA on 2/4/5/7/9/11, .1-.4 timezone alternates
--    12-99    Locals    other cities the explicit map doesn't name
--   101-199   News
--   201-399   Sports
--   401-499   Documentary   (from Direct's "US: FACTUAL"; 32 of 36 also on Sanctum)
--   501-899   Entertainment
--   901-1099  Movies
--  1101-1199  4K
--  1201-1599  PPV
--     2000+   Tier 2 event groups (Part 8b), kept clear of everything above
--
-- Widened Sept 2026 when the whitelist stopped policing anything but Locals: the kept groups now
-- take whatever the providers carry. Tier 1 went 471 -> 672 (+43%), nearly all of it Sports
-- (10 -> 118); the other groups grew modestly once duplicate provider copies were merged.
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Part 8: Channel numbering ──'

-- ── LA Locals ─────────────────────────────────────────────────────────────

UPDATE dispatcharr_channels_channel SET channel_number = 2
WHERE LOWER(tvg_id) = 'cbskcbs.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 4
WHERE LOWER(tvg_id) = 'nbcknbc.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 5
WHERE LOWER(tvg_id) = 'cwktla.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 7
WHERE LOWER(tvg_id) = 'abckabc.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 9
WHERE name ILIKE '%KCAL%'
  AND channel_group_id IN (
    SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals'
  );

UPDATE dispatcharr_channels_channel SET channel_number = 11
WHERE LOWER(tvg_id) = 'foxkttv.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

-- ── Denver (.1) ───────────────────────────────────────────────────────────

UPDATE dispatcharr_channels_channel SET channel_number = 2.1
WHERE LOWER(tvg_id) = 'cbskcnc.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 4.1
WHERE LOWER(tvg_id) = 'nbckusa.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 7.1
WHERE LOWER(tvg_id) = 'abckmgh.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 11.1
WHERE LOWER(tvg_id) = 'foxkdvr.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

-- ── Chicago (.2) ──────────────────────────────────────────────────────────

UPDATE dispatcharr_channels_channel SET channel_number = 2.2
WHERE LOWER(tvg_id) = 'cbswbbm.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 4.2
WHERE LOWER(tvg_id) = 'nbcwmaq.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 7.2
WHERE LOWER(tvg_id) = 'abcwls.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 11.2
WHERE LOWER(tvg_id) = 'foxwfld.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

-- ── New York (.3) ─────────────────────────────────────────────────────────

UPDATE dispatcharr_channels_channel SET channel_number = 2.3
WHERE LOWER(tvg_id) = 'cbswcbs.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 4.3
WHERE LOWER(tvg_id) = 'nbcwnbc.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 5.3
WHERE LOWER(tvg_id) = 'cwwpix.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 7.3
WHERE LOWER(tvg_id) = 'abcwabc.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 11.3
WHERE LOWER(tvg_id) = 'foxwnyw.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

-- ── Miami (.4) ────────────────────────────────────────────────────────────

UPDATE dispatcharr_channels_channel SET channel_number = 2.4
WHERE LOWER(tvg_id) = 'cbswfor.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 4.4
WHERE LOWER(tvg_id) = 'nbcwtvj.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 7.4
WHERE LOWER(tvg_id) = 'abcwplg.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

UPDATE dispatcharr_channels_channel SET channel_number = 11.4
WHERE LOWER(tvg_id) = 'foxwsvn.us'
  AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals');

-- ── Name the locals by city ──────────────────────────────────────────────
-- The numbers above are unambiguous (whole = LA, .1-.4 = alternates), but the provider names
-- aren't: LA's NBC is "NBC 4 (KNBC)" while Denver's is "NBC 9 (KUSA)", so 4 and 4.1 sit next to
-- each other reading "4" and "9". Tuning the wrong one looks like an OTA failover fault, because
-- the alternates have no HDHR stream behind them.
--
-- Canonical name per tvg_id — assignment, not a suffix append, so it's idempotent no matter what
-- the provider renames things to between syncs.

UPDATE dispatcharr_channels_channel c
   SET name = m.canonical
  FROM (VALUES
    ('cbskcbs.us', 'CBS 2 KCBS · Los Angeles'),
    ('nbcknbc.us', 'NBC 4 KNBC · Los Angeles'),
    ('cwktla.us',  'CW 5 KTLA · Los Angeles'),
    ('abckabc.us', 'ABC 7 KABC · Los Angeles'),
    ('foxkttv.us', 'FOX 11 KTTV · Los Angeles'),

    ('cbskcnc.us', 'CBS KCNC · Denver'),
    ('nbckusa.us', 'NBC KUSA · Denver'),
    ('abckmgh.us', 'ABC KMGH · Denver'),
    ('foxkdvr.us', 'FOX KDVR · Denver'),

    ('cbswbbm.us', 'CBS WBBM · Chicago'),
    ('nbcwmaq.us', 'NBC WMAQ · Chicago'),
    ('abcwls.us',  'ABC WLS · Chicago'),
    ('foxwfld.us', 'FOX WFLD · Chicago'),

    ('cbswcbs.us', 'CBS WCBS · New York'),
    ('nbcwnbc.us', 'NBC WNBC · New York'),
    ('cwwpix.us',  'CW WPIX · New York'),
    ('abcwabc.us', 'ABC WABC · New York'),
    ('foxwnyw.us', 'FOX WNYW · New York'),

    ('cbswfor.us', 'CBS WFOR · Miami'),
    ('nbcwtvj.us', 'NBC WTVJ · Miami'),
    ('abcwplg.us', 'ABC WPLG · Miami'),
    ('foxwsvn.us', 'FOX WSVN · Miami')
  ) AS m(tvg, canonical)
 WHERE LOWER(c.tvg_id) = m.tvg
   AND c.channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals')
   AND c.name IS DISTINCT FROM m.canonical;

-- KCAL is matched by name (it has no consistent provider tvg_id), same as its numbering above.
UPDATE dispatcharr_channels_channel
   SET name = 'CBS 9 KCAL · Los Angeles'
 WHERE channel_number = 9
   AND name ILIKE '%KCAL%'
   AND channel_group_id = (SELECT id FROM dispatcharr_channels_channelgroup WHERE name = 'Locals')
   AND name IS DISTINCT FROM 'CBS 9 KCAL · Los Angeles';

-- ── Locals the explicit map doesn't name ─────────────────────────────────
-- Everything above assigns a specific number to a specific tvg_id: LA on 2/4/5/7/9/11 with
-- .1-.4 timezone alternates. That covers the locals this lineup was built around — but providers
-- carry locals for dozens of other cities (Austin, Birmingham, …), and those kept whatever number
-- they arrived with, which ran straight through Entertainment's 401+ block. That's what put
-- "ABC 24 (KVUE)" on 416 underneath "Bounce HD".
--
-- They go just above the explicit LA block, at 12-99, ordered by name for stability across
-- runs. (They used to sit at 700-799, which Entertainment now needs.)
WITH extra_locals AS (
  SELECT c.id, 12 + ROW_NUMBER() OVER (ORDER BY c.name, c.id) - 1 AS new_number
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'Locals'
    AND c.auto_created = true
    -- Anything the explicit map already claimed sits below 100; leave those alone.
    AND (c.channel_number IS NULL OR c.channel_number >= 100)
)
UPDATE dispatcharr_channels_channel c
   SET channel_number = e.new_number
  FROM extra_locals e
 WHERE c.id = e.id;

\echo 'All locals numbered.'

-- ── Locals name cleanup: strip redundant "City: " prefix ───────────────────
-- Raw provider names are "Los Angeles: CBS 2 (KCBS)", "Denver: CBS 4 (KCNC)",
-- etc. The city is redundant once the .1/.2/.3/.4 channel-number suffix (or
-- distinct 3-digit number for the smaller markets) already disambiguates —
-- and it's what was crowding the Xadarr TV guide (Joe, 2026-08-11).
UPDATE dispatcharr_channels_channel c
SET name = regexp_replace(c.name, '^[^:]+:\s*', '')
FROM dispatcharr_channels_channelgroup g
WHERE g.id = c.channel_group_id
  AND g.name = 'Locals'
  AND c.name ~ '^[^:]+:\s*';

\echo 'Locals — City: prefix stripped from names.'

-- ── News 101+ ─────────────────────────────────────────────────────────────

WITH news_ranked AS (
  SELECT c.id, DENSE_RANK() OVER (ORDER BY c.tvg_id) AS tvg_rank
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'News' AND c.auto_created = true
)
UPDATE dispatcharr_channels_channel c
SET channel_number = 100 + n.tvg_rank
FROM news_ranked n WHERE c.id = n.id;

\echo 'News numbered (101+).'

-- ── Sports 201+ ───────────────────────────────────────────────────────────

WITH sports_ranked AS (
  SELECT c.id, DENSE_RANK() OVER (ORDER BY c.tvg_id) AS tvg_rank
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'Sports' AND c.auto_created = true
)
UPDATE dispatcharr_channels_channel c
SET channel_number = 200 + n.tvg_rank
FROM sports_ranked n WHERE c.id = n.id;

\echo 'Sports numbered (201+).'

-- ── Documentary 301+ ──────────────────────────────────────────────────────

WITH docu_ranked AS (
  SELECT c.id, DENSE_RANK() OVER (ORDER BY c.tvg_id) AS tvg_rank
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'Documentary' AND c.auto_created = true
)
UPDATE dispatcharr_channels_channel c
SET channel_number = 400 + n.tvg_rank
FROM docu_ranked n WHERE c.id = n.id;

\echo 'Documentary numbered (301+).'

-- ── Entertainment 401+ ────────────────────────────────────────────────────

WITH entmt_ranked AS (
  SELECT c.id, DENSE_RANK() OVER (ORDER BY c.tvg_id) AS tvg_rank
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'Entertainment' AND c.auto_created = true
)
UPDATE dispatcharr_channels_channel c
SET channel_number = 500 + n.tvg_rank
FROM entmt_ranked n WHERE c.id = n.id;

\echo 'Entertainment numbered (401+).'

-- ── Movies 501+ ───────────────────────────────────────────────────────────

WITH movies_ranked AS (
  SELECT c.id, DENSE_RANK() OVER (ORDER BY c.tvg_id) AS tvg_rank
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'Movies' AND c.auto_created = true
)
UPDATE dispatcharr_channels_channel c
SET channel_number = 900 + n.tvg_rank
FROM movies_ranked n WHERE c.id = n.id;

\echo 'Movies numbered (501+).'

-- ── 4K 601+ ───────────────────────────────────────────────────────────────

WITH uhd_ranked AS (
  SELECT c.id, ROW_NUMBER() OVER (ORDER BY c.tvg_id, c.name) AS rn
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = '4K' AND c.auto_created = true
)
UPDATE dispatcharr_channels_channel c
SET channel_number = 1100 + u.rn
FROM uhd_ranked u WHERE c.id = u.id;

\echo '4K numbered (601+).'

-- ── PPV 901+ ──────────────────────────────────────────────────────────────

WITH ppv_ranked AS (
  SELECT c.id, ROW_NUMBER() OVER (ORDER BY c.name) AS rn
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE g.name = 'PPV' AND c.auto_created = true
)
UPDATE dispatcharr_channels_channel c
SET channel_number = 1200 + u.rn
FROM ppv_ranked u WHERE c.id = u.id;

\echo 'PPV numbered (901+).'

-- ── Tier 2 numbering: keep the event groups out of Tier 1's ranges ────────
-- Tier 1 owns 2–11 (locals), 101+ (News), 201+ (Sports), 301+ (Documentary), 401+
-- (Entertainment), 501+ (Movies), 601+ (4K) and 901+ (PPV). Tier 2 channels get their number from
-- the group's auto_sync_channel_start, which knows nothing about those ranges — so a provider's
-- "UK: Sky Sports Plus" set landed on 101-140 and sat directly on top of the News block, and
-- another group starting at 1 landed on the locals. 138 numbers ended up with two channels each,
-- and in the guide one silently masks the other: Fox News on 112 was replaced by Sky Sports Plus
-- 40, which is how this was noticed at all.
--
-- Everything outside Tier 1 is therefore renumbered from 2000 up, ordered by group then name so
-- the assignment is stable across runs and doesn't reshuffle on every sync.
\echo ''
\echo '── Part 8b: Tier 2 numbering (2000+, clear of Tier 1) ──'

WITH renumbered AS (
  SELECT c.id,
         2000 + ROW_NUMBER() OVER (ORDER BY g.name, c.name, c.id) - 1 AS new_number
  FROM dispatcharr_channels_channel c
  JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
  WHERE c.auto_created = true
    AND g.name NOT IN ('Entertainment','Movies','News','Sports','Documentary','Locals','4K','PPV')
)
UPDATE dispatcharr_channels_channel c
   SET channel_number = r.new_number
  FROM renumbered r
 WHERE c.id = r.id
   AND c.channel_number IS DISTINCT FROM r.new_number;

SELECT COUNT(*) AS part8b_colliding_numbers_remaining FROM (
  SELECT channel_number FROM dispatcharr_channels_channel
  WHERE channel_number IS NOT NULL
  GROUP BY channel_number HAVING COUNT(*) > 1
) x;

\echo 'Part 8b — Tier 2 renumbered clear of the curated lineup.'

-- ── Verify locals ─────────────────────────────────────────────────────────

\echo ''
\echo 'Part 8 — locals with stream counts:'
SELECT c.channel_number, c.name, c.tvg_id,
  (SELECT COUNT(*) FROM dispatcharr_channels_channelstream WHERE channel_id = c.id) AS stream_count
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name = 'Locals'
ORDER BY c.channel_number;

-- ═══════════════════════════════════════════════════════════════════════════
-- PART 6B: Locals-specific whitelist enforcement
--
-- Runs AFTER Part 9 to catch any channels the provider sync may have added
-- after Part 6 already ran (sync race condition).  Also catches Locals
-- channels with NULL tvg_id, which Part 6's IS NOT NULL guard misses.
--
-- Keep only auto_created Locals channels whose tvg_id is in the approved
-- list; delete everything else (null tvg_id or unrecognised tvg_id).
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Part 6B: Locals-specific whitelist enforcement ──'

CREATE TEMP TABLE _approved_locals (tvg_id text);
INSERT INTO _approved_locals VALUES
  -- LA Locals
  ('CBSKCBS.us'),('NBCKNBC.us'),('CWKTLA.us'),('ABCKABC.us'),('FOXKTTV.us'),
  -- Denver
  ('CBSKCNC.us'),('NBCKUSA.us'),('ABCKMGH.us'),('FOXKDVR.us'),
  -- Chicago
  ('CBSWBBM.us'),('NBCWMAQ.us'),('ABCWLS.us'),('FOXWFLD.us'),
  -- New York
  ('CBSWCBS.us'),('NBCWNBC.us'),('CWWPIX.us'),('ABCWABC.us'),('FOXWNYW.us'),
  -- Miami
  ('CBSWFOR.us'),('NBCWTVJ.us'),('ABCWPLG.us'),('FOXWSVN.us'),
  -- Other locals (approved extras)
  ('ABCKVUE.us'),('ABCWAAY.us'),('ABCWABMDT2.us'),('ABCWEAR.us'),('ABCWFTV.us'),('ABCWJXX.us'),
  ('CBSKEYE.us'),('CBSWHNT.us'),('CBSWIAT.us'),('CBSWJAX.us'),('CBSWKMG.us'),('CBSWKRG.us'),('CBSWTSP.us'),
  ('CWWCWJ.us'),('CWWKCF.us'),('CWWTOG.us'),('CWWTTO.us'),
  ('FOXKTBC.us'),('FOXWALA.us'),('FOXWBRC.us'),('FOXWFOX.us'),('FOXWOFL.us'),('FOXWTVT.us'),('FOXWZDX.us'),
  ('NBCKXAN.us'),('NBCWAFF.us'),('NBCWESH.us'),('NBCWFLA.us'),('NBCWPMI.us'),('NBCWSFA.us'),('NBCWTLV.us'),('NBCWTVJ.us'),('NBCWVTM.us'),
  ('NBCWTHR.us'),
  ('NewsKCAL.us');

SELECT COUNT(*) AS part6b_locals_to_delete
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name = 'Locals'
  AND c.auto_created = true
  AND (c.tvg_id IS NULL OR c.tvg_id = '' OR LOWER(c.tvg_id) NOT IN (SELECT LOWER(tvg_id) FROM _approved_locals));

DO $$
DECLARE _bad_locals int[];
BEGIN
  SELECT ARRAY(
    SELECT c.id FROM dispatcharr_channels_channel c
    JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
    WHERE g.name = 'Locals' AND c.auto_created = true
      AND (c.tvg_id IS NULL OR c.tvg_id = '' OR LOWER(c.tvg_id) NOT IN (SELECT LOWER(tvg_id) FROM _approved_locals))
  ) INTO _bad_locals;

  DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id = ANY(_bad_locals);
  DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id = ANY(_bad_locals);
  DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id = ANY(_bad_locals);
  DELETE FROM dispatcharr_channels_channel                 WHERE id         = ANY(_bad_locals);
END $$;

-- Deduplicate: for each tvg_id keep MIN(id), merge all streams onto it
CREATE TEMP TABLE _locals_survivors AS
SELECT LOWER(c.tvg_id) AS tvg_id_lower, MIN(c.id) AS survivor_id
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name = 'Locals' AND c.auto_created = true
  AND c.tvg_id IS NOT NULL AND c.tvg_id != ''
GROUP BY LOWER(c.tvg_id);

-- Move unique streams from non-survivors to survivor
UPDATE dispatcharr_channels_channelstream cs
SET channel_id = s.survivor_id
FROM dispatcharr_channels_channel c
JOIN _locals_survivors s ON LOWER(c.tvg_id) = s.tvg_id_lower AND c.id != s.survivor_id
WHERE cs.channel_id = c.id
  AND NOT EXISTS (
    SELECT 1 FROM dispatcharr_channels_channelstream
    WHERE channel_id = s.survivor_id AND stream_id = cs.stream_id
  );

-- Force-remove remaining channelstream entries from non-survivors, then delete them
DO $$
DECLARE _dead int[];
BEGIN
  SELECT ARRAY(
    SELECT c.id FROM dispatcharr_channels_channel c
    JOIN _locals_survivors s ON LOWER(c.tvg_id) = s.tvg_id_lower AND c.id != s.survivor_id
    JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
    WHERE g.name = 'Locals' AND c.auto_created = true
  ) INTO _dead;
  DELETE FROM dispatcharr_channels_channelstream           WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channelprofilemembership WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channeloverride         WHERE channel_id = ANY(_dead);
  DELETE FROM dispatcharr_channels_channel                 WHERE id         = ANY(_dead);
END $$;

SELECT COUNT(*) AS part6b_locals_remaining
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name = 'Locals' AND c.auto_created = true;

-- ═══════════════════════════════════════════════════════════════════════════
-- FINAL SUMMARY
-- ═══════════════════════════════════════════════════════════════════════════

\echo ''
\echo '── Channel counts by group ──'
SELECT g.name, COUNT(c.id) AS channel_count
FROM dispatcharr_channels_channelgroup g
LEFT JOIN dispatcharr_channels_channel c ON c.channel_group_id = g.id
WHERE g.name IN (
  'Entertainment','Movies','News','Sports','Documentary','Locals','4K','PPV',
  'Direct - Entmt','Direct - Movies','Direct - News','Direct - Sports',
  'Direct - Factual','Direct - Locals','Favorites'
)
GROUP BY g.id, g.name
ORDER BY g.name;

\echo ''
\echo '── Channel totals ──'
SELECT
  COUNT(*)                                     AS total,
  COUNT(*) FILTER (WHERE auto_created = true)  AS auto_created,
  COUNT(*) FILTER (WHERE auto_created = false) AS manual
FROM dispatcharr_channels_channel;

\echo ''
\echo '── Remaining Direct channels (should be 0) ──'
SELECT COUNT(*) AS direct_channels_remaining
FROM dispatcharr_channels_channel c
JOIN dispatcharr_channels_channelgroup g ON g.id = c.channel_group_id
WHERE g.name LIKE 'Direct -%' AND c.auto_created = true;

\echo ''
\echo '============================================================'
\echo ' Maintenance complete.'
\echo '============================================================'
