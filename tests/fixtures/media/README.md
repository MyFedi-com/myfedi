# Media fixtures

Tiny 1 s (64x64 for video) files for the sniff and probe tests, and two larger videos for the rendition tests (W2.1b):
720p, which gains 480p and 360p copies, and a 480x854 portrait one, which gains a 360p copy. Every file is under 30 KB;
no bitrate had to be lowered. The rendition fixtures were made with ffmpeg 9.0.2, outside the test image.
The others were made with the ffmpeg 7.1 in the test image (`docker build --target test`), from the repo root, with `ffmpeg -v error -y` in front of each command:

```bash
ffmpeg -f lavfi -i testsrc=size=64x64:rate=10 -f lavfi -i sine=frequency=440 -t 1 -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest tests/fixtures/media/video_h264.mp4
ffmpeg -f lavfi -i testsrc=size=64x64:rate=10 -t 1 -c:v libvpx-vp9 tests/fixtures/media/video_vp9.webm
ffmpeg -f lavfi -i testsrc=size=64x64:rate=10 -t 1 -c:v mpeg4 tests/fixtures/media/video_mpeg4.mp4
ffmpeg -f lavfi -i sine=frequency=440 -t 1 -c:a libmp3lame -b:a 32k tests/fixtures/media/audio.mp3
ffmpeg -i tests/fixtures/media/audio.mp3 -f lavfi -i color=red:size=64x64:duration=1 -map 0:a -map 1:v -c:a copy -c:v mjpeg -disposition:v attached_pic -id3v2_version 3 tests/fixtures/media/audio_cover.mp3
ffmpeg -f lavfi -i sine=frequency=440 -t 1 -c:a aac tests/fixtures/media/audio.m4a
ffmpeg -f lavfi -i sine=frequency=440 -t 1 -c:a libopus tests/fixtures/media/audio_opus.ogg
printf 'this is not a video\n' > tests/fixtures/media/not_media.mp4
ffmpeg -f lavfi -i testsrc=size=1280x720:rate=10 -f lavfi -i sine=frequency=440 -t 1 -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest tests/fixtures/media/video_720p.mp4
ffmpeg -f lavfi -i testsrc=size=480x854:rate=10 -t 1 -c:v libx264 -pix_fmt yuv420p tests/fixtures/media/video_portrait.mp4
ffmpeg -i tests/fixtures/media/video_h264.mp4 -map 0 -c copy -bsf:v h264_metadata=colour_primaries=3:transfer_characteristics=3:matrix_coefficients=3 tests/fixtures/media/video_reserved_colour.mp4
```

`audio_cover.mp3` differs from the plan's command. The plan's `-frames:v 1 -map 0 -map 1` cut the audio to 0.05 s,
so this one maps `0:a` and `1:v` and gives the colour source a `duration=1`.

`audio.m4a` has the `M4A ` major brand (`ftypM4A `), so no `-brand` flag is needed.

| File | Codec | Container | Purpose |
|---|---|---|---|
| `video_h264.mp4` | h264 + aac | mp4 | accepted video |
| `video_vp9.webm` | vp9 | webm | accepted video |
| `video_mpeg4.mp4` | mpeg4 | mp4 | rejected codec |
| `audio.mp3` | mp3 | mp3 | accepted audio, no picture |
| `audio_cover.mp3` | mp3 + mjpeg picture | mp3 | accepted audio with cover |
| `audio.m4a` | aac | mp4 (`M4A `) | accepted audio |
| `audio_opus.ogg` | opus | ogg | accepted audio |
| `not_media.mp4` | none | none | text bytes with a media name |
| `video_720p.mp4` | h264 + aac, 1280x720 | mp4 | renditions at 480p and 360p; the harness's video |
| `video_portrait.mp4` | h264, 480x854, no audio | mp4 | a portrait rendition, scaled by its width |
| `video_reserved_colour.mp4` | h264 + aac | mp4 | `video_h264.mp4` with its colour labels set to 3, a value the standard reserves; the test image's ffmpeg 7.1 refuses to decode it as it is |
