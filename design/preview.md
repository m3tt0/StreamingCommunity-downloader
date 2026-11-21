# Preview — measured before it was built

A preview lets someone watch a title in the browser before downloading it, to
judge the picture. It must therefore show **the rendition a download takes**,
untouched, and it must not cost the Raspberry Pi the panel runs on anything
that a glance does not justify.

## What the host serves (read off a live title, Nov 2026)

- Master playlist on the video host (`vixcloud.cc`), two variants (720p at
  1.8 Mbps, 480p at 1.08 Mbps, `avc1.64001f`), separate audio renditions per
  language, subtitle renditions.
- Media playlists: VOD, 8-second MPEG-TS segments (~1100 for a 2.5 h film),
  AES-128 with `URI="/storage/enc.key"` relative to the video host, segments on
  a CDN host.
- **CORS is open and the referer is not checked**: playlists, segments and
  `enc.key` all answer `Access-Control-Allow-Origin: *` with or without a
  referer, from any `Origin`.
- The declared resolution is the variant's, not the picture's: Inception's
  "1280x720" variant decodes to 1280×534 (2.40:1). The player shows both.

## The four shapes measured

Same workload for each: four jumps into the film (offsets 0, 250, 550, 900),
eight segments of video plus eight of audio from each (64 s of film per jump),
fetched two at a time as hls.js does, **repeated back to back for 120 s** so
the CPU and the SoC temperature have time to move. Jellyfin and Komga paused,
cool-down to within 1 °C of the baseline between shapes. Raspberry Pi 4 B
(4 × A72, 3.7 GB), passive case, ambient start 60 °C, no throttling at any point
(`get_throttled` 0, `in0_lcrit_alarm` 0, no USB/ext4 errors in the kernel log).

| Shape | Panel CPU per minute of film | System CPU (avg) | Peak SoC temp | Wall per 4 jumps |
|---|---|---|---|---|
| A. Clip: download, decrypt, FFmpeg remux, serve an MP4 | **1.62 s** | 78 % | 71.6 °C | ~10.9 s |
| B1. Panel relay, decrypting | **0.75 s** | 70 % | 71.6 °C | ~3.8 s |
| B2. Panel relay, bytes passed through (browser decrypts) | **0.52 s** | 45 % | 67.2 °C | ~2.9 s |
| C. Browser reads the host directly | **0.01 s** | 33 %\* | 64.3 °C\* | — |

\* In C the load left on the Pi is the *simulated browser*, which ran on the Pi
for the test and opened a fresh TLS connection per segment; in real use that
work happens on the viewer's device. The panel's own process used 0.35 s of CPU
in 120 s.

Opening a preview (iframe → embed through cloudscraper → master playlist) is
the same in every shape and costs the panel **~0.08 s of CPU and ~1 s** of
wall time per opening (three runs on the live source).

## Decision

**C by default, B2 as the automatic fallback.** C costs the Pi nothing per
minute watched. B2 exists because the panel may reach the host through a proxy
or VPN that the browser does not have (an ISP block — see `network.explain()`);
hls.js falls back to it on a fatal network error and the browser remembers.
B1 was rejected: decrypting on the Pi buys nothing hls.js cannot do itself.
A was rejected twice over — three times the CPU of B2 for a fixed excerpt, and
a seek means another FFmpeg run.

The relay is bounded: the client addresses upstream URLs only by index into
lists the panel read from the host's own playlists, the key URL is pinned to
`_KEY_HOSTS`, and every relayed segment holds a slot of `segment_budget()`.

## Not covered

AnimeUnity moved to `animeunity.cx` during this work, and its `/archivio`,
`/info_api` and `/embed-url` routes answer 404 there. That breaks anime search
and downloads in the panel, independent of the preview; the anime preview goes
through the same `_get_embed_content()` as the download and was verified only
against a stub.

## Windows, buffer and start (Nov 21 2026)

First real use: slow to start, and stalls. Measured from the Pi on a 110-minute film (829
segments of 8 s): vixcloud answers **every segment in about one second, whatever its size**
(180 KB audio and 2 MB video alike, TTFB 0.06 s). That is ~8× real time in steady state, so
the waits are the start and every seek, and a one-second hiccup with a 30 s buffer.

- **Window.** A preview is by default 10 minutes (5 / 10 / whole, remembered per browser).
  The panel now always serves the media playlists, cut to the segments covering
  `minutes` from `start`, with `#EXT-X-ENDLIST`; segments and key stay the host's in direct
  mode. The jump buttons cut a new window from the same session instead of seeking. The
  sequence number keeps each segment's original value: AES-128 without an explicit IV uses
  it as the IV. This bounds what a glance costs; it does not make the first frame sooner.
- **Playlists read at open**, side by side (~0.1 s), and served from the session: the browser
  starts without its own round trips to the host.
- **Buffer** 90–120 s ahead instead of 30–60, `startFragPrefetch`, and a visible
  "Caricamento…" while the player waits, so a second of buffering does not read as a freeze.
