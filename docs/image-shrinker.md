# The image shrinker's protocol

Every uploaded picture is stored at 10 MiB at most (`app/image_cap.py`). An external service, the *shrinker*, can make a
larger one fit. It is optional: without `IMAGE_SHRINKER_URL` a picture over the cap is refused.

| Setting | Meaning |
|---|---|
| `IMAGE_SHRINKER_URL` | The service's base URL, e.g. `http://shrinker:8080`. Reachable only on a private network. |
| `IMAGE_SHRINKER_TOKEN` | Sent as `Authorization: Bearer <token>`. |

With it set, a picture up to 100 MiB is accepted, and the client APIs tell apps so. The whole request must still be
within `MAX_CONTENT_LENGTH` (100 MiB by default, the other form fields included) and the reverse proxy's limit, so the
pictures of an album share that.

## The call

    POST /v1/shrink?max_bytes=10485760&max_side=2000

The body is the picture as uploaded, with its `Content-Length`. `max_side` is `MEDIA_IMAGE_MAX_DIMENSION`. The answer is
`200` with the smaller picture as its body, at most `max_bytes` long, and a `Content-Type` of `image/jpeg` or
`image/webp` (for transparency). The service should turn the picture as its EXIF says and keep no metadata.

Any other status or type, a longer body, or no answer within 45 seconds refuses the upload as too large, and a warning
is logged with the status or the kind of failure.

## What PieFed does itself

- A GIF or an SVG over the cap is refused, not sent.
- The smaller copy takes the original's place before the upload is checked and stored, so everything that applies to any
  upload applies to it: the type check, the re-encoding, the metadata stripping, the blocked-image check.
- Whether the original says it was made by AI (C2PA) is read before it is replaced, and marks the post.
