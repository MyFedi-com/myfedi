# A picture for video posts that came without one

Date: 2026-12-12. Status: implemented.

## Problem

In Tube mode on the modern UI most cards showed the ▶ placeholder rather than a picture. A tube card shows
`post.image`, and two common kinds of video post arrive without one:

1. **YouTube links.** Ingest asks the video's watch page (`youtu.be/<id>`) for its OpenGraph image. YouTube often
   answers a server with a consent or bot-check page instead, so no image is found.
2. **Links straight to a video file**, mostly Mastodon `.mp4` attachments in microblog posts. No picture of the
   video exists anywhere.

## Design

`video_thumbnail` (`app/shared/tasks/media.py`), a Celery task, gives a video post its picture:

- **YouTube.** Every video's thumbnail is at `https://img.youtube.com/vi/<id>/hqdefault.jpg`, which YouTube serves to
  servers. The id must be YouTube's 11 characters (`[A-Za-z0-9_-]`) before it goes into the URL.
- **A video file.** The head of the file is fetched with `Range: bytes=0-<MEDIA_MAX_BYTES - 1>`, capped at
  `MEDIA_MAX_BYTES` (10 MiB, the existing cap on a peer's other media) and `MEDIA_MAX_SECONDS`. A server that ignores
  the range and sends more than the cap gives no picture. The head is probed and validated as an upload is
  (`validate_probe`: h264, vp9 or av1, real dimensions), so only what an upload may be reaches the decoder. ffmpeg
  then takes the frame a tenth of the way in (`THUMBNAIL_AT`, as for uploads) in the upload sandbox, or the first
  frame when the head ends before that point. The frame is saved as an upload's thumbnail is, and goes to S3 when S3
  is on.
- **Both.** The picture is copied at an uploaded video's sizes (512 and 1200) by `make_image_sizes_async`, so readers
  load it from this server, never from YouTube or the peer. A picture the resizer could not copy is not kept. It is
  attached with `UPDATE ... WHERE image_id IS NULL`, so a picture that arrived in the meantime (an Update) wins, and
  ours is removed.

Which posts want one (`wants_video_thumbnail`, `app/shared/media.py`): a video post with no picture, not deleted, not
an upload (`probe_media` makes those thumbnails), whose URL is a YouTube video or a video file (`is_video_url`).
Embedded players such as PeerTube's are left alone, because their peers send a picture.

## When it runs

- `queue_video_thumbnail` queues the task through `task_selector` once the post is committed: in `create_post` after
  `Post.new` (a peer's post), and in `edit_post` after its commit (a local post).
- Never on the inbox path (C4 ruling R2): the fetch is the background task's.
- Only while `cache_remote_images_locally` is on. With that off, nothing is fetched for a picture, as before.
- `flask video-thumbnails` runs the task for the video posts already stored, newest first, one at a time in the
  command's own process. Running it on a live instance is the operator's call.

## Not changed

- The existing OpenGraph lookup on ingest stays. The task is a fallback for posts that lookup left with no picture.
- Video posts whose peer sent a picture (PeerTube, Loops) keep it as before, and it is still not copied locally.
