# A picture of its own for every video post

Date: 2026-12-12, extended 2026-12-13 (peers' pictures and Loops video files). Status: implemented.

## Problem

In Tube mode on the modern UI most cards showed the ▶ placeholder rather than a picture. A tube card shows
`post.image`, and two common kinds of video post arrive without one:

1. **YouTube links.** Ingest asks the video's watch page (`youtu.be/<id>`) for its OpenGraph image. YouTube often
   answers a server with a consent or bot-check page instead, so no image is found.
2. **Links straight to a video file**, mostly Mastodon `.mp4` attachments in microblog posts. No picture of the
   video exists anywhere.

3. **Pictures a peer sent for a video post** (PeerTube's, Loops' preview, the one Lemmy sends for a YouTube link).
   `Post.new` never copied a video post's picture, so readers loaded it from the peer. Since 2026-12-13 they are copied
   here too.
4. **A loops.video link**, whose stored picture is the video file itself (the players play `post.image.source_url`).
   Its tube card's `<img>` named the `.mp4`.

## Design

`video_thumbnail` (`app/shared/tasks/media.py`), a Celery task, gives a video post a picture of its own. What it does
depends on `video_thumbnail_kind` (`app/shared/media.py`):

- **NEW**, a post with no picture, whose URL is a YouTube video or a video file: as below.
- **COPY**, a peer's picture not copied here yet: copied at a video's sizes. One the resizer cannot copy is marked
  `local_copy_failed` by the resizer and not tried again.
- **FRAME**, a picture that is a video file: a frame, at most 512 px on its longer side, becomes the File's
  `thumbnail_path` (marked `thumbnail_written_by_us`). `source_url` keeps naming the video, so the player is unchanged.
  A file with no frame is marked `local_copy_failed` and not tried again.

For a NEW post:

- **YouTube.** Every video's thumbnail is at `https://img.youtube.com/vi/<id>/hqdefault.jpg`, which YouTube serves to
  servers. The id must be YouTube's 11 characters (`[A-Za-z0-9_-]`) before it goes into the URL.
- **A video file.** The head of the file is fetched with `Range: bytes=0-<MEDIA_MAX_BYTES - 1>`, capped at
  `MEDIA_MAX_BYTES` (10 MiB, the existing cap on a peer's other media) and `MEDIA_MAX_SECONDS`. A server that ignores
  the range and sends more than the cap gives no picture. A file not made for streaming keeps its index (moov) at its
  end, so its head alone cannot be read (most Mastodon files on the first backfill run). When the head cannot be
  probed and the server's `Content-Range` gives the file's length, the last `MEDIA_MAX_BYTES` at most are fetched by a
  second `Range` request and written at their own offset in a sparse file: the index tells ffmpeg where the first
  frames in the head are. An answer that is not the part asked for gives no picture. The head is probed and validated as an upload is
  (`validate_probe`: h264, vp9 or av1, real dimensions), so only what an upload may be reaches the decoder. ffmpeg
  then takes the frame a tenth of the way in (`THUMBNAIL_AT`, as for uploads) in the upload sandbox, or the first
  frame when the head ends before that point. The frame is saved as an upload's thumbnail is, and goes to S3 when S3
  is on.
- **Both.** The picture is copied at an uploaded video's sizes (512 and 1200) by `make_image_sizes_async`, so readers
  load it from this server, never from YouTube or the peer. A picture the resizer could not copy is not kept. It is
  attached with `UPDATE ... WHERE image_id IS NULL`, so a picture that arrived in the meantime (an Update) wins, and
  ours is removed.

None of it applies to a deleted post, a post with no URL, or an upload (`probe_media` makes those thumbnails), or to
a picture already copied, already marked, or not a peer's (no `http` URL). A PeerTube post with no picture is left
alone: its watch page is not a file.

## When it runs

- `queue_video_thumbnail` queues the task through `task_selector` once the post is committed: in `create_post` after
  `Post.new` (a peer's post), and in `edit_post` after its commit (a local post).
- Never on the inbox path (C4 ruling R2): the fetch is the background task's.
- Only while `cache_remote_images_locally` is on. With that off, nothing is fetched for a picture, as before.
- `flask video-thumbnails` runs the task for the video posts already stored that may need it (no picture, or a
  picture neither copied nor marked), newest first, one at a time in the command's own process. Running it on a live
  instance is the operator's call.

## Tube frame

Some file hosts refuse servers outright: one answers a server's request with 429, one with a bot challenge (403),
one hangs up, while a reader's browser gets the same file. The task cannot make a picture for those posts. In the
modern UI's Tube cards, a post with no picture whose link is a video file (`video_sources`) shows the file's first
frame instead, read by the reader's browser: a muted `<video preload="metadata">` with no controls, its source at
`#t=0.1` so browsers that paint nothing at offset 0 paint a frame. A picture that is itself a video file (a Loops post
whose frame failed) counts as none, so its file is used the same way. The card's link takes the click.

- The reader's browser asks the file's host for the start of the file, as the post's own player and the feed teaser's
  video already do, for every such card on the page. The Owner chose this over the placeholder (2026-12-14).
- Low-bandwidth mode and audio keep the placeholder. A blurred card blurs the frame as it would the picture.
- On an onion, the media proxy rewrites the source as it does the player's.

## Not changed

- The existing OpenGraph lookup on ingest stays. The task is a fallback for posts that lookup left with no picture.
- A peer's later Update with a new picture is copied by `update_post_from_activity`, as before (it always copied
  video pictures, at 170 and 512).
