# C2S stage 18: copies of other servers' videos: design

Date: 2026-12-22. Follows `2026-12-21-c2s-media-design.md` (C2S stage 17), whose §4 holds the Owner's values for
this stage and whose §6 left it out.

## 1. Intent

A client of the C2S API loads media only from its account's own server (stage 17, M2 and M5): the other server never
learns who is reading. Stage 17 gave this server's own uploads a playable `Document`; a video from another server
still has only its link, which the client can open in a browser but not play. This stage lets the client play such a
video from this server: on its first play the server fetches a copy, at most 480p, keeps it while it is being
watched, and serves it from here.

## 2. Prior art

- **This repository's onion media proxy** (`2026-10-19-onion-media-proxy-design.md`, `app/onion_media*.py`): fetches
  remote media for onion pages into a capped disk cache. Signed addresses (not an open proxy), SSRF-guarded fetches
  with a size cap, a throughput floor and a disk reserve, video never fetched in the request (a Celery queue and a 503
  with `Retry-After`), a negative cache, Caddy serving hits through `X-Accel-Redirect` (Range, ETag) so no web worker
  streams, and least-recently-used eviction by mtime. **Reused**: this stage is that design with a different trigger
  (a reader's play, not an onion page), a different store and an added transcode.
- **This repository's upload renditions** (W2.1b, V3; `app/shared/ffmpeg.py`): 480p and 360p H.264 copies of an
  upload, by the short side, with address-space, thread and time limits on ffmpeg. **Reused** for the transcode.
- **Mastodon's remote media cache**: downloads remote attachments when it receives them, and `tootctl media remove`
  deletes them after a number of days. It fetches every video it receives, whether or not anyone plays it; this stage
  fetches on first play (the Owner's choice), which costs the first viewer a wait and saves fetching what nobody
  watches.
- **PeerTube redundancy**: one PeerTube server mirrors another's videos to share its load, by agreement between the
  two. A different purpose (the origin's bandwidth, not the reader's privacy), and its HLS layout is PeerTube's own.
- **Lemmy's pict-rs proxy mode**: proxies remote images for privacy; images only, no video.

## 3. Options

Where the copy is made:
- **A. On first play, queued, the client waiting (chosen; the Owner, 2026-12-21).** Nothing is fetched for a video
  nobody plays. The first viewer waits for the fetch and, for a larger video, the transcode.
- **B. When the post arrives (Mastodon's way).** No first wait, but every remote video is fetched, most never played.
- **C. Streamed through as it is fetched.** No wait, but a web worker or a stream proxy holds each play, the 480p
  limit cannot be applied, and the other server sees a fetch at the moment someone plays.

Which videos (the Owner, 2026-12-22): **video files and fediverse videos**; a video site's page (YouTube, Vimeo and
the others `is_video_hosting_site` names) gets no copy, since fetching one needs a scraper that breaks as the sites
change and is against their terms.

Larger than 480p (the Owner, 2026-12-22): **a file at most 480p when the other server offers one, else a 480p
transcode** of the smallest larger one.

Where they play (the Owner, 2026-12-22): **through the C2S API only**; web pages are unchanged.

## 4. Decisions

The Owner's values: at most 480p (by the short side, as the upload renditions); at most 500 MB a video, fetched and
kept; kept 7 days after its last play; 20 GB in all; **2 copies made at once**. Each is a setting with that default
(§6).

Technical choices made while designing (no policy values introduced): the store, the signed address and the queue
follow the onion proxy; a refused or failed copy is remembered for the onion proxy's hour; a copy is H.264 and AAC in
MP4 so every client plays it; the address names the reader, so a copy is served only to someone who may read the post.

## 5. Behaviour

- **V1, which posts.** A post that is not deleted, of type video, whose video is held elsewhere: either its `url` is a
  video file (`is_video_url`) on another server, or it was filed from a fediverse `Video` object (its `url` is that
  object's id). Not one whose `url` is a video site's page (`is_video_hosting_site`), and not this server's own upload
  (stage 17's M5 gives that).
- **V2, the reader's answer.** Where stage 17's M5 applies (an owner's reads with a token), a V1 post's object carries,
  besides its Link, a `Document`: `mediaType` `video/mp4`, `url` the copy's address on the owner's domain, and
  `duration` (and `width` and `height`, scaled to 480p at most) when the object said them. The address is
  `/c2s/video/<post id>/<signature>`, the signature an HMAC of the post's id and the reader's id with the server's
  secret key: not an open proxy, and of no use to anyone the reader does not give it to.
- **V3, playing.** `GET` (and `HEAD`) of the address:
  - a wrong signature, a post that is not V1, or a reader who is gone, banned or may no longer read the post: 404;
  - the copy is ready: an empty answer with `X-Accel-Redirect` naming it, which the web server serves itself (Range,
    ETag), so no web worker streams the video; it counts as a play (V6);
  - no copy yet: the copy is queued (one per post, however many ask), and the answer is 503 with `Retry-After`;
  - the copy was refused or failed within the last hour (V5): 404, and nothing is queued.
- **V4, making the copy.** At most 2 at once, across every worker (a Redis slot, as the onion proxy's); the others
  wait in the queue. Every fetch is the onion proxy's (no address that reaches this host's own network, by any
  redirect; no cookies or `Referer`; a throughput floor; the disk reserve), stops at 500 MB, and is refused beyond.
  - A video file: that file.
  - A fediverse video: its object, fetched again from its id, names its files in `url` (PeerTube: `Link`s with a
    `mediaType` of `video/mp4` and a `height`, beside an HLS playlist whose `tag` names the same). The largest whose
    short side is at most 480 is taken; when none is, the smallest larger one. An object naming no `video/mp4` file is
    refused.
  - The fetched file is probed (`run_ffprobe`). Kept as it is when it is H.264 video (with AAC sound, or none) in MP4
    with a short side of at most 480; otherwise transcoded with the upload renditions' limits to 480p (by the short
    side, never enlarged) H.264 and AAC in MP4, its index at the front. A copy larger than 500 MB is refused.
- **V5, refused or failed.** A fetch that fails, a file too large, no playable file, a probe or transcode that fails:
  nothing is kept, and the post is remembered as failed for an hour, during which V3 answers 404.
- **V6, keeping.** A play (V3's ready answer) refreshes the copy's last play, at most once an hour. A copy unplayed for
  7 days is deleted. When the copies pass 20 GB, the least recently played are deleted first until they are at 90%; a
  new copy that would not fit is not started. A deleted or edited post's copy is deleted with it (an edit can change
  its video).
- **V7, what does not change.** Web pages, the outbox, the actor, everything sent to other servers, and this server's
  own uploads.

## 6. Settings

| Setting | Default | |
|---|---|---|
| `VIDEO_COPY_DIR` | (unset: the feature is off, and V2 adds nothing) | where copies are kept, served by the web server |
| `VIDEO_COPY_MAX_SIDE` | 480 | the short side of a copy, in pixels |
| `VIDEO_COPY_MAX_BYTES` | 500 MB | a fetch and a copy |
| `VIDEO_COPY_KEEP_DAYS` | 7 | after the last play |
| `VIDEO_COPY_CAP_BYTES` | 20 GB | all copies |
| `VIDEO_COPY_AT_ONCE` | 2 | copies made at once |

The web server needs, for the address in V3, what the onion site has for its proxy: an `X-Accel-Redirect` answer
served from `VIDEO_COPY_DIR`. The packaged Caddyfile gains it.

## 7. Not in this stage

The client's player (the app's own spec); copies for web pages; HLS of copies; a copy made before anyone plays;
captions and chapters; audio from other servers.
