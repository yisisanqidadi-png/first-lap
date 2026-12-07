"""Build a small test video with both a burned-in subtitle and an SRT track.

Why this exists: `ocr` and `subs` are the two "see" paths that keep the ears
honest, and neither can be validated against a real recording without shipping
one. This synthesizes a known script, renders it as (a) bottom-of-frame text
and (b) a real subtitle track, so each path can be checked against ground truth.

    python test/make-sample.py
    -> test/sample-hardsub.mp4   (burned-in)
    -> test/sample-subs.mkv      (same video + embedded SRT track)
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FONT = r"C:\Windows\Fonts\msyh.ttc"
WIDTH, HEIGHT, FPS = 1280, 720, 25

CUES = [
    (0.0, 2.0, "第一段 这是硬字幕测试"),
    (2.0, 4.0, "第二段 DeepSeek Harness"),
    (4.0, 6.0, "第三段 faster-whisper 转写"),
    (6.0, 8.0, "第四段 OCR 识别测试"),
]


def srt_time(seconds):
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return "%02d:%02d:%02d,000" % (int(hours), int(minutes), int(secs))


def write_srt(path):
    lines = []
    for index, (start, end, text) in enumerate(CUES, 1):
        lines += [str(index), "%s --> %s" % (srt_time(start), srt_time(end)), text, ""]
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))
    return path


def build_video(path):
    import av
    from PIL import Image, ImageDraw, ImageFont

    title_font = ImageFont.truetype(FONT, 54)
    body_font = ImageFont.truetype(FONT, 46)

    container = av.open(path, "w")
    stream = container.add_stream("mpeg4", rate=FPS)
    stream.width, stream.height = WIDTH, HEIGHT
    stream.pix_fmt = "yuv420p"
    stream.bit_rate = 2_500_000

    total = int(CUES[-1][1] * FPS)
    for index in range(total):
        now = index / FPS
        cue = next((c for c in CUES if c[0] <= now < c[1]), CUES[-1])
        image = Image.new("RGB", (WIDTH, HEIGHT), (24, 24, 30))
        draw = ImageDraw.Draw(image)
        draw.text((60, 80), "样例幻灯片", font=title_font, fill=(240, 240, 245))
        draw.text((60, 200), "这一段用来验证画面文字识别", font=body_font, fill=(150, 200, 255))
        # Burned-in subtitle band, the shape `ocr --region bottom` is built for.
        draw.rectangle([0, int(HEIGHT * 0.72), WIDTH, HEIGHT], fill=(0, 0, 0))
        draw.text((80, int(HEIGHT * 0.79)), cue[2], font=body_font, fill=(255, 255, 255))
        frame = av.VideoFrame.from_image(image)
        for packet in stream.encode(frame):
            container.mux(packet)

    for packet in stream.encode():
        container.mux(packet)
    container.close()
    return path


def mux_subtitles(video, srt, out):
    import imageio_ffmpeg
    import subprocess

    exe = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [exe, "-hide_banner", "-nostdin", "-v", "error", "-y",
         "-i", video, "-i", srt, "-map", "0:v", "-map", "1:s",
         "-c:v", "copy", "-c:s", "srt", out],
        capture_output=True,
    )
    if proc.returncode != 0:
        raise SystemExit("mux failed: " + proc.stderr.decode("utf-8", "replace")[-600:])
    return out


if __name__ == "__main__":
    video = os.path.join(HERE, "sample-hardsub.mp4")
    srt = os.path.join(HERE, "sample.srt")
    mkv = os.path.join(HERE, "sample-subs.mkv")
    build_video(video)
    write_srt(srt)
    mux_subtitles(video, srt, mkv)
    print("video:", video, os.path.getsize(video), "bytes")
    print("srt:  ", srt)
    print("mkv:  ", mkv, os.path.getsize(mkv), "bytes")
    print("cues: ", len(CUES))
