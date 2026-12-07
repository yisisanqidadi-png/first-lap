#!/usr/bin/env python
"""dsh-hearing sidecar.

One verb per process, six verbs. Everything is JSON on stdout; failures go to
stderr as JSON with a non-zero exit code. No network access at runtime except
the `fetch` verb, and its Whisper weights are downloaded once by setup.ps1 and
read from disk after that.

    python ears.py probe      --path <file>
    python ears.py transcribe --path <file> [--language zh] [--model small] [--outdir <dir>]
    python ears.py frames     --path <file> [--count 6] [--times 1.5,7,12] [--outdir <dir>]
    python ears.py subs       --path <file> [--stream 0] [--outdir <dir>]
    python ears.py ocr        --path <file> [--region bottom|top|full] [--interval 2] [--outdir <dir>]
    python ears.py fetch      --url <page> [--audio-only] [--outdir <dir>]

Decoding goes through PyAV, whose wheels carry their own FFmpeg libraries, so
there is no system ffmpeg dependency on Windows.
"""

import argparse
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
import traceback

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def emit(obj):
    """Write one JSON document to stdout and exit 0."""
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()
    sys.exit(0)


def fail(message, code=2, **extra):
    """Write a JSON error to stderr and exit non-zero."""
    sys.stderr.write(json.dumps({"error": message, **extra}, ensure_ascii=False))
    sys.stderr.flush()
    sys.exit(code)


def human_duration(seconds):
    """Format seconds as 1h02m03s / 2m03s / 3s."""
    seconds = int(round(seconds or 0))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return "%dh%02dm%02ds" % (hours, minutes, secs)
    if minutes:
        return "%dm%02ds" % (minutes, secs)
    return "%ds" % secs


def stamp(seconds):
    """Format seconds as HH:MM:SS (or MM:SS under an hour)."""
    seconds = int(round(seconds or 0))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return "%02d:%02d:%02d" % (hours, minutes, secs)
    return "%02d:%02d" % (minutes, secs)


def require_file(path):
    """Reject anything that is not an existing regular file."""
    if not path:
        fail("path is required", 2)
    if not os.path.isfile(path):
        fail("no such file: %s" % path, 3)
    return os.path.abspath(path)


def open_container(path):
    """Open a media file with PyAV, translating failures into a stable error."""
    import av

    try:
        return av.open(path)
    except Exception as exc:  # noqa: BLE001 - any decoder failure is one case
        fail("cannot decode %s: %s" % (os.path.basename(path), exc), 4)


def cmd_probe(args):
    """Report streams and duration without decoding any audio or video."""
    import av

    path = require_file(args.path)
    container = open_container(path)
    try:
        duration = float(container.duration) / 1_000_000 if container.duration else None
        audio = []
        for stream in container.streams.audio:
            audio.append(
                {
                    "index": stream.index,
                    "codec": stream.codec_context.name,
                    "sample_rate": stream.rate,
                    "channels": stream.channels,
                }
            )
        video = []
        for stream in container.streams.video:
            video.append(
                {
                    "index": stream.index,
                    "codec": stream.codec_context.name,
                    "width": stream.codec_context.width,
                    "height": stream.codec_context.height,
                    "fps": float(stream.average_rate) if stream.average_rate else None,
                }
            )
        subtitles = []
        for stream in container.streams.subtitles:
            subtitles.append({"index": stream.index, "codec": stream.codec_context.name})
        # A subtitle stream means the file can be read as text without any ASR.
        emit(
            {
                "ok": True,
                "path": path,
                "name": os.path.basename(path),
                "size_bytes": os.path.getsize(path),
                "duration_s": round(duration, 3) if duration else None,
                "duration_human": human_duration(duration) if duration else None,
                "audio_streams": audio,
                "video_streams": video,
                "subtitle_streams": subtitles,
                "has_audio": len(audio) > 0,
                "has_video": len(video) > 0,
                "has_subtitles": len(subtitles) > 0,
                "hint": (
                    "有字幕轨，可以先抽字幕；没有音频流则无法转写。"
                    if subtitles
                    else ("没有音频流，无法转写。" if not audio else None)
                ),
            }
        )
    finally:
        container.close()


def decode_audio(path, sample_rate=16000):
    """Decode the first audio stream to mono float32 at 16 kHz.

    Returns (samples, note). Whisper expects 16 kHz mono; doing the conversion
    here means every container/codec combination lands on the same path.
    """
    import av
    import numpy as np

    container = open_container(path)
    try:
        if not container.streams.audio:
            fail("file has no audio stream: %s" % os.path.basename(path), 5)
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
        chunks = []
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray()[0])
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray()[0])
        if not chunks:
            fail("decoded zero audio samples", 5)
        samples = np.concatenate(chunks).astype(np.float32) / 32768.0
        return samples, None
    finally:
        container.close()


def local_model_dir(model_name):
    """Return a folder that already holds the weights for `model_name`, or None.

    faster-whisper reads a directory directly and skips huggingface_hub's cache
    resolution when given one: no revision lookup, no snapshot-completeness
    check, no network. That matters because a cache entry written by one hub
    release can look "incomplete" to another — this one records the repo's
    README and .gitattributes in its tree, and setup.ps1 only ever fetched the
    model files — even though every file inference needs is on disk.
    """
    root = os.environ.get("DSH_HEARING_MODEL_DIR") or os.path.join(
        os.path.expanduser("~"), ".dsh", "plugin-runtime", "dsh-hearing", "models"
    )
    if not os.path.isdir(root):
        return None
    candidates = [
        os.path.join(root, model_name),
        os.path.join(root, "faster-whisper-%s" % model_name),
        os.path.join(root, "models--Systran--faster-whisper-%s" % model_name),
    ]
    for repo in list(candidates):
        snapshots = os.path.join(repo, "snapshots")
        if os.path.isdir(snapshots):
            for revision in sorted(os.listdir(snapshots), reverse=True):
                candidates.append(os.path.join(snapshots, revision))
    for candidate in candidates:
        if os.path.isfile(os.path.join(candidate, "model.bin")) and os.path.isfile(
            os.path.join(candidate, "config.json")
        ):
            return candidate
    return None


def load_model(model_name):
    """Load (or fail cleanly on) a faster-whisper model from local weights."""
    from faster_whisper import WhisperModel

    model_dir = os.environ.get("DSH_HEARING_MODEL_DIR") or None
    options = {
        "device": "cpu",
        "compute_type": "int8",
        "download_root": model_dir,
    }
    # Weights on disk win over a hub cache lookup; the name is only a fallback.
    target = local_model_dir(model_name) or model_name
    # `local_files_only` is what keeps runtime inference from ever reaching the
    # network, but it only exists on newer releases.
    offline = os.environ.get("DSH_HEARING_ALLOW_DOWNLOAD") != "1"
    try:
        if offline:
            return WhisperModel(target, local_files_only=True, **options)
        return WhisperModel(target, **options)
    except TypeError:
        # Older release without `local_files_only`. Retry with the *same* target
        # (a local model directory when one exists) rather than the bare model
        # name, which would send the lookup to the hub and quietly download.
        try:
            return WhisperModel(target, **options)
        except Exception as exc:  # noqa: BLE001
            fail(
                "cannot load model %r: %s" % (model_name, exc),
                6,
                hint="模型没有就位：先跑 dsh-hearing/setup.ps1 下载权重。",
            )
    except Exception as exc:  # noqa: BLE001
        fail(
            "cannot load model %r: %s" % (model_name, exc),
            6,
            hint="模型没有就位：先跑 dsh-hearing/setup.ps1 下载权重。",
        )


CJK_CHAR = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")
CJK_PUNCT = "，。！？；：、（）【】《》“”‘’…—·"


def join_texts(parts):
    """Join ASR fragments the way the language needs.

    Whisper returns fragments, not sentences: English fragments must be joined
    with a space or the transcript reads "Hello there.How are you?" — Chinese
    fragments must not be, or every character pair gets a gap. A fragment that
    starts or ends with a CJK character (or Chinese punctuation) joins flush;
    everything else gets one space, unless whitespace is already there.
    """
    text = ""
    for part in parts:
        if not text:
            text = part
            continue
        previous, following = text[-1], part[0]
        flush = (
            previous.isspace()
            or following.isspace()
            or previous in CJK_PUNCT
            or CJK_CHAR.match(previous) is not None
            or CJK_CHAR.match(following) is not None
        )
        text += part if flush else " " + part
    return text


def group_segments(segments, gap=1.2, span=45.0):
    """Merge ASR segments into readable paragraphs.

    A paragraph breaks on a long pause or when it would outgrow `span` seconds,
    which keeps the Markdown readable without discarding timing.
    """
    blocks = []
    current = None
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        if current is None:
            current = {"start": seg.start, "end": seg.end, "texts": [text]}
            continue
        if seg.start - current["end"] > gap or seg.end - current["start"] > span:
            blocks.append(current)
            current = {"start": seg.start, "end": seg.end, "texts": [text]}
        else:
            current["texts"].append(text)
            current["end"] = seg.end
    if current is not None:
        blocks.append(current)
    return [
        {
            "start": round(b["start"], 2),
            "end": round(b["end"], 2),
            "text": join_texts(b["texts"]),
        }
        for b in blocks
    ]


def workspace_outdir(path):
    """Return `<workspace>/.dsh-hearing/out` for the workspace holding `path`.

    The host normally passes `--outdir`; this fallback keeps the sidecar usable
    on its own and, crucially, keeps artifacts inside a directory the file tools
    can read. Its cwd is the runtime dir, which is outside every workspace.
    """
    registry = os.path.join(os.path.expanduser("~"), ".dsh", "storages", "workspace.json")
    try:
        with open(registry, "r", encoding="utf-8") as handle:
            tables = json.load(handle).get("tables", {}).get("workspaces", {})
    except (OSError, ValueError):
        return None
    target = os.path.abspath(path)
    best = None
    for entry in tables.values():
        root = entry.get("path") if isinstance(entry, dict) else None
        if not root:
            continue
        root = os.path.abspath(root)
        try:
            inside = os.path.commonpath([target, root]) == root
        except ValueError:  # different drives
            inside = False
        if inside and (best is None or len(root) > len(best)):
            best = root
    return os.path.join(best, ".dsh-hearing", "out") if best else None


def resolve_outdir(path, requested):
    """Pick the artifact directory: explicit flag, then workspace, then cwd."""
    return requested or workspace_outdir(path) or os.path.join(os.getcwd(), ".dsh-hearing", "out")


def artifact_path(outdir, stem, suffix, source):
    """A path that does not silently overwrite another file's artifact.

    Names come from the media basename (truncated), so `talk.mp4` in two folders
    — or two long titles that truncate identically — used to land on one file
    and the second call quietly replaced the first, both reporting success. Each
    artifact records its absolute source; when the name is taken by a different
    source, a short digest separates them.
    """
    candidate = os.path.join(outdir, "%s%s" % (stem, suffix))
    if not os.path.exists(candidate):
        return candidate
    try:
        with open(candidate, encoding="utf-8", errors="replace") as handle:
            head = handle.read(800)
    except OSError:
        head = ""
    if os.path.abspath(source) in head:
        return candidate
    digest = hashlib.sha1(os.path.abspath(source).encode("utf-8")).hexdigest()[:8]
    return os.path.join(outdir, "%s-%s%s" % (stem, digest, suffix))


def write_transcript(path, blocks, meta, outdir):
    """Write the transcript as Markdown and return its absolute path."""
    base = os.path.splitext(os.path.basename(path))[0]
    safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in base)[:80] or "audio"
    outdir = resolve_outdir(path, outdir)
    os.makedirs(outdir, exist_ok=True)
    target = artifact_path(outdir, safe, ".transcript.md", path)

    lines = [
        "# 转写：%s" % os.path.basename(path),
        "",
        "- 来源：%s" % os.path.abspath(path),
        "- 时长：%s" % meta["duration_human"],
        "- 模型：faster-whisper `%s`（CPU int8）" % meta["model"],
        "- 语种：%s（置信度 %.2f）" % (meta["language"], meta["language_probability"]),
        "- 段落：%d 段 / %d 字" % (len(blocks), meta["chars"]),
        "",
    ]
    chapters = meta.get("chapters") or []
    if chapters:
        lines.append("## 章节")
        lines.append("")
        for chapter in chapters:
            lines.append("- **[%s]** %s" % (stamp(chapter["start"]), chapter["title"]))
        lines.append("")
    lines.extend(["## 正文", ""])
    for block in blocks:
        lines.append("**[%s]**  %s" % (stamp(block["start"]), block["text"]))
        lines.append("")
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))
    return os.path.abspath(target)


def cmd_transcribe(args):
    """Transcribe one media file and write a Markdown transcript beside it."""
    path = require_file(args.path)
    started = time.time()

    model = load_model(args.model)
    samples, _ = decode_audio(path)
    duration = len(samples) / 16000.0

    segments, info = model.transcribe(
        samples,
        language=None if args.language in ("auto", "", None) else args.language,
        beam_size=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        # Names and jargon the decoder would otherwise phoneticise.
        initial_prompt=args.prompt or None,
        # Keeping context off avoids the repetition loops Whisper falls into on
        # long silence or music; paragraphs are still joined by group_segments.
        condition_on_previous_text=False,
    )
    raw = list(segments)
    blocks = group_segments(raw)
    text = "".join(block["text"] for block in blocks)

    meta = {
        "model": args.model,
        "duration_human": human_duration(duration),
        "language": getattr(info, "language", "unknown"),
        "language_probability": float(getattr(info, "language_probability", 0.0) or 0.0),
        "chars": len(text),
    }
    chapters = build_chapters(blocks, duration)
    meta["chapters"] = chapters
    transcript_path = write_transcript(path, blocks, meta, args.outdir)
    elapsed = time.time() - started

    emit(
        {
            "ok": True,
            "path": path,
            "name": os.path.basename(path),
            "transcript_path": transcript_path,
            "duration_s": round(duration, 2),
            "duration_human": meta["duration_human"],
            "model": args.model,
            "language": meta["language"],
            "language_probability": meta["language_probability"],
            "segments": len(blocks),
            "chars": meta["chars"],
            "elapsed_s": round(elapsed, 1),
            "speed_vs_realtime": round(duration / elapsed, 2) if elapsed > 0 else None,
            "chapters": chapters,
            "preview": text[:1200],
            "truncated": len(text) > 1200,
            "hint": "全文在 transcript_path；需要细节就分段读取那个文件。",
        }
    )


def parse_time_list(values, duration=None, limit=None):
    """Parse user-supplied timestamps into seconds.

    Negative values are dropped (a caller may subtract a margin), values at or
    past the end are dropped, and both are *counted separately* so the failure
    can name the real reason instead of blaming the video's length for a
    negative input. A non-numeric token is a hard error rather than a silently
    shorter list — otherwise `"abc,12"` would quietly capture only 12s.

    @returns (targets, skipped_past_end, ignored_negative)
    """
    targets = []
    skipped = 0
    ignored = 0
    for raw in values:
        token = str(raw).strip()
        if not token:
            continue
        try:
            value = round(float(token), 3)
        except ValueError:
            fail("times 里有无法解析的时间点：%r（要秒数，例如 12.5,30,95）" % token, 15)
        if value < 0:
            ignored += 1
            continue
        if duration is not None and duration > 0 and value >= duration:
            skipped += 1
            continue
        targets.append(value)
    return sorted(set(targets))[:limit], skipped, ignored


def grab_frame(container, stream, target):
    """Seek to `target` seconds and return (frame, actual seconds)."""
    try:
        container.seek(int(target * 1_000_000), backward=True, any_frame=False)
    except Exception:  # noqa: BLE001 - some containers refuse seeks
        pass
    frame = None
    for candidate in container.decode(stream):
        frame = candidate
        if candidate.time is None or candidate.time >= target:
            break
    if frame is None:
        return None, None
    actual = float(frame.time) if frame.time is not None else float(target)
    return frame, actual


def require_targets(targets, skipped, ignored, duration):
    """Return the target list, or fail naming *why* it came back empty.

    A blanket "past the end of the video" is wrong for a list of negatives:
    `-1,5` on a 4-second clip drops -1 for being negative and 5 for being past
    the end, and the caller needs both facts to fix the call.
    """
    if targets:
        return targets
    reasons = []
    if skipped:
        reasons.append("%d 个超出视频时长（%s）" % (skipped, human_duration(duration) if duration else "未知"))
    if ignored:
        reasons.append("%d 个为负数（已忽略）" % ignored)
    fail(
        "times 里没有可用的时间点：%s" % ("、".join(reasons) if reasons else "全部为空"),
        15,
        duration_s=round(duration, 2) if duration else None,
    )


def pick_frames(path, count, times):
    """Return (targets, skipped_past_end) for either explicit times or a count."""
    container = open_container(path)
    try:
        duration = float(container.duration) / 1_000_000 if container.duration else 0.0
    finally:
        container.close()

    if times:
        targets, skipped, ignored = parse_time_list(times, duration, limit=64)
        return require_targets(targets, skipped, ignored, duration), skipped

    if duration <= 0:
        return [0.0], 0
    count = max(1, min(int(count), 32))
    # Midpoints avoid the black first/last frame on most edits.
    step = duration / (count + 1)
    return [round(step * (i + 1), 3) for i in range(count)], 0


def scene_signature(frame, width=64, height=36):
    """A tiny grayscale fingerprint of one frame, for cut detection."""
    import numpy as np

    small = frame.reformat(width=width, height=height, format="gray")
    return np.asarray(small.to_ndarray(), dtype=np.float32) / 255.0


def pick_scene_frames(path, count, step, threshold):
    """Sample at shot boundaries instead of on a fixed grid.

    Decoding every frame of a 43-minute video costs minutes of CPU, so this
    walks the timeline at `step` seconds, fingerprints each sample, and keeps
    the moments where the picture actually changed. The caller re-captures the
    chosen times at full resolution — nothing here touches image quality.

    The cut level is adaptive (median + 6x MAD) with a floor, so a video with
    steady soft transitions does not drown in false cuts, and a static screen
    still yields evenly spaced samples instead of a single frame.

    @returns (targets, info)
    """
    import numpy as np

    container = open_container(path)
    try:
        if not container.streams.video:
            fail("file has no video stream: %s" % os.path.basename(path), 7)
        stream = container.streams.video[0]
        duration = float(container.duration) / 1_000_000 if container.duration else 0.0
        if duration <= 0:
            fail("读不到时长，无法按切点取样", 7)

        step = max(0.2, float(step))
        # Bound the analysis itself: ~1200 seeks stays inside the tool timeout.
        max_samples = 1200
        if duration / step > max_samples:
            step = duration / max_samples
        sample_times = [round(i * step, 2) for i in range(int(duration / step))]

        previous = None
        diffs = []
        for target in sample_times:
            frame, actual = grab_frame(container, stream, target)
            if frame is None:
                continue
            signature = scene_signature(frame)
            if previous is not None:
                diffs.append((actual, float(np.abs(signature - previous).mean())))
            previous = signature
    finally:
        container.close()

    if not diffs:
        fail("没有可分析的帧", 7)

    values = np.array([value for _, value in diffs], dtype=np.float32)
    # Adaptive level: the 85th percentile keeps the strongest ~15% of moments,
    # with an absolute floor so a static video does not treat sensor noise as a
    # cut. A strict median+MAD rule missed gradual changes entirely — a screen
    # recording barely ever jumps, it slides.
    level = max(float(threshold), float(np.percentile(values, 85)))

    peaks = []
    for index in range(1, len(diffs) - 1):
        time, value = diffs[index]
        if value >= level and value >= diffs[index - 1][1] and value >= diffs[index + 1][1]:
            peaks.append((round(time, 2), value))
    if not peaks:  # a single spike at the very edge still counts
        strongest = max(diffs, key=lambda item: item[1])
        if strongest[1] >= level:
            peaks.append((round(strongest[0], 2), strongest[1]))

    # Strongest first, but never two samples closer than half a stride: the
    # earlier version took the top N by score and produced three frames inside
    # four seconds while ignoring the other three minutes.
    min_gap = max(1.5, duration / max(1, count) / 2.0)
    chosen = []
    for time, _value in sorted(peaks, key=lambda item: item[1], reverse=True):
        if all(abs(time - other) >= min_gap for other in chosen):
            chosen.append(time)
        if len(chosen) >= count:
            break

    # Then spend any leftover budget on the biggest uncovered gaps, so a video
    # with two cuts still gives `count` different moments instead of two.
    while len(chosen) < count:
        edges = [0.0] + sorted(chosen) + [duration]
        gaps = [(edges[i + 1] - edges[i], i) for i in range(len(edges) - 1)]
        widest, index = max(gaps)
        if widest < 1.0:
            break
        chosen.append(round((edges[index] + edges[index + 1]) / 2, 2))

    targets = sorted(round(time, 2) for time in chosen)[: max(1, count)]

    info = {
        "mode": "scene",
        "step_s": round(step, 2),
        "samples": len(diffs) + 1,
        "cuts": len(peaks),
        "cut_level": round(level, 3),
        "min_gap_s": round(min_gap, 2),
    }
    return targets, info


def grid_shape(count, cell_aspect=16.0 / 9.0):
    """Columns and rows for a contact sheet.

    Fewest wasted cells first, then the sheet closest to landscape 16:9 — a
    square grid of 16:9 frames (3x3 for eight frames) leaves a black hole that
    reads like a black video frame, and looks nothing like the source.
    """
    best = None
    for columns in range(1, count + 1):
        rows = int(math.ceil(count / float(columns)))
        waste = columns * rows - count
        sheet_aspect = (columns * cell_aspect) / float(rows)
        # Prefer sheets at least a bit wider than tall, then nearest to 16:9.
        narrow = 0 if sheet_aspect >= 1.2 else 1
        score = (waste, narrow, abs(math.log(sheet_aspect / cell_aspect)))
        if best is None or score < best[0]:
            best = (score, columns, rows)
    return best[1], best[2]


def label_font(size):
    """A bold font at roughly `size` px, falling back to the bitmap default."""
    from PIL import ImageFont

    for candidate in (
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "DejaVuSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default()


def write_contact_sheet(images, labels, outdir, stem):
    """Tile frames into ONE image, each cell at its original resolution.

    The point is context, not storage: a model that can open one sheet sees a
    whole stretch of the video in a single call, instead of one `read_image`
    per frame. Cells are never downscaled — the timestamp sits in the corner
    and a grey border keeps neighbouring shots distinguishable.
    """
    from PIL import Image, ImageDraw

    width, height = images[0].size
    columns, rows = grid_shape(len(images))
    sheet = Image.new("RGB", (columns * width, rows * height), (12, 12, 12))
    draw = ImageDraw.Draw(sheet)
    font = label_font(max(18, height // 26))
    pad = max(6, height // 120)
    border = max(2, height // 360)

    for index, (image, label) in enumerate(zip(images, labels)):
        column, row = index % columns, index // columns
        x, y = column * width, row * height
        sheet.paste(image.convert("RGB"), (x, y))
        box = draw.textbbox((0, 0), label, font=font)
        text_width, text_height = box[2] - box[0], box[3] - box[1]
        draw.rectangle(
            [x + pad, y + pad, x + pad * 2 + text_width, y + pad * 2 + text_height],
            fill=(0, 0, 0),
        )
        draw.text((x + pad * 2, y + pad * 2 - box[1]), label, font=font, fill=(255, 255, 255))
        draw.rectangle([x, y, x + width - 1, y + height - 1], outline=(100, 100, 100), width=border)

    # Any leftover cell is marked, not left black: a black square in a contact
    # sheet reads as "the video went black here", which it did not.
    if len(images) < columns * rows:
        empty_font = label_font(max(24, height // 10))
        for index in range(len(images), columns * rows):
            column, row = index % columns, index // columns
            x, y = column * width, row * height
            draw.rectangle(
                [x, y, x + width - 1, y + height - 1],
                fill=(22, 22, 22),
                outline=(70, 70, 70),
                width=border,
            )
            box = draw.textbbox((0, 0), "—", font=empty_font)
            draw.text(
                (x + (width - (box[2] - box[0])) // 2, y + (height - (box[3] - box[1])) // 2 - box[1]),
                "—",
                font=empty_font,
                fill=(90, 90, 90),
            )

    target = os.path.join(outdir, "%s.sheet.png" % stem)
    sheet.save(target)
    return target, columns, rows


def cmd_frames(args):
    """Capture video frames to PNG so a text-only model can look at them."""
    path = require_file(args.path)
    outdir = resolve_outdir(path, args.outdir)
    os.makedirs(outdir, exist_ok=True)
    base = os.path.splitext(os.path.basename(path))[0]
    safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in base)[:60] or "video"

    grid = args.layout == "grid"
    scene_info = None
    if args.mode == "scene" and not args.times:
        targets, scene_info = pick_scene_frames(path, max(1, int(args.count)), args.scene_step, args.scene_threshold)
        skipped_past_end = 0
    else:
        targets, skipped_past_end = pick_frames(path, args.count, args.times)
    if grid:
        targets = targets[:16]
    columns = grid_shape(len(targets))[0] if grid else 0
    container = open_container(path)
    saved = []
    images = []
    try:
        if not container.streams.video:
            fail("file has no video stream: %s" % os.path.basename(path), 7)
        stream = container.streams.video[0]
        for target in targets:
            frame, actual = grab_frame(container, stream, target)
            if frame is None:
                continue
            # Report when the frame was really taken. A seek past the end lands
            # on the last frame, and labelling it with the requested timestamp
            # would hand the model a frame it believes came from elsewhere.
            actual = round(actual, 2)
            image = frame.to_image()
            if grid:
                images.append(image)
                entry = {"time_s": actual, "time": stamp(actual)}
            else:
                target_path = os.path.join(
                    outdir, "%s.%02d.%s.png" % (safe, len(saved) + 1, stamp(actual).replace(":", "")),
                )
                image.save(target_path)
                entry = {"time_s": actual, "time": stamp(actual), "path": os.path.abspath(target_path)}
            if abs(actual - target) > 0.5:
                entry["requested_s"] = round(target, 2)
            saved.append(entry)
    finally:
        container.close()

    if not saved:
        fail("could not capture any frame", 7)

    if grid:
        for index, entry in enumerate(saved):
            entry["cell"] = {"row": index // columns, "column": index % columns}
        sheet_path, columns, rows = write_contact_sheet(images, [entry["time"] for entry in saved], outdir, safe)
        width, height = images[0].size
        emit(
            {
                "ok": True,
                "path": path,
                "layout": "grid",
                "mode": args.mode,
                "scene": scene_info,
                "sheet_path": os.path.abspath(sheet_path),
                "columns": columns,
                "rows": rows,
                "cell_size": [width, height],
                "sheet_size": [columns * width, rows * height],
                "frames": saved,
                "count": len(saved),
                "skipped_past_end": skipped_past_end,
                "hint": "整段用一张图看完：每格左上角是取帧时间，格子按行优先排列。"
                        "要看清某一格的细节，再用 times 单独取那一秒。",
            }
        )
        return

    emit(
        {
            "ok": True,
            "path": path,
            "layout": "separate",
            "mode": args.mode,
            "scene": scene_info,
            "frames": saved,
            "count": len(saved),
            "skipped_past_end": skipped_past_end,
            "hint": "逐张用 read_image 看；先看一张判断画面类型，再决定要不要看其余。",
        }
    )


def safe_base(path, limit=80):
    """A filename fragment that survives every filesystem quirk."""
    base = os.path.splitext(os.path.basename(path))[0]
    return "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in base)[:limit] or "media"


def build_chapters(blocks, duration, max_span=240.0, min_gap=6.0, limit=24):
    """Split a transcript into navigable chapters.

    A chapter starts on a pause long enough to read as a topic break, or after
    four minutes when the speaker never pauses. This is what makes a two-hour
    recording skimmable without reading it end to end.
    """
    chapters = []
    current = None
    previous_end = 0.0
    for block in blocks:
        title = (block.get("text") or "").strip()
        if not title:
            continue
        if current is None:
            current = {"start": block["start"], "title": title[:60]}
        elif (block["start"] - current["start"] >= max_span) or (block["start"] - previous_end >= min_gap):
            chapters.append(current)
            current = {"start": block["start"], "title": title[:60]}
        previous_end = block["end"]
    if current is not None:
        chapters.append(current)
    if len(chapters) > limit:
        step = len(chapters) / float(limit)
        chapters = [chapters[min(len(chapters) - 1, int(i * step))] for i in range(limit)]
    return chapters


def ffmpeg_exe():
    """Path to the static ffmpeg shipped by imageio-ffmpeg."""
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # noqa: BLE001
        fail(
            "ffmpeg 不可用：%s" % exc,
            8,
            hint="运行 dsh-hearing/setup.ps1 安装 imageio-ffmpeg。",
        )


def run_ffmpeg(args, timeout=900):
    """Run ffmpeg with argv, never through a shell."""
    try:
        proc = subprocess.run(
            [ffmpeg_exe(), "-hide_banner", "-nostdin", "-v", "error", "-y", *args],
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        fail("ffmpeg 超时", 9)
    if proc.returncode != 0:
        fail("ffmpeg 失败：%s" % proc.stderr.decode("utf-8", "replace")[-800:], 9)


SRT_TAG = re.compile(r"<[^>]+>|\{[^}]*\}")
# Bitmap subtitle codecs: they carry pictures, so `-c:s srt` fails before the
# "empty track" branch below could explain why. Check the codec up front.
BITMAP_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvdsub"}


def parse_srt(text):
    """Parse SRT into timed blocks, dropping markup and empty cues."""
    blocks = []
    for chunk in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()):
        lines = [line for line in chunk.split("\n") if line.strip()]
        if len(lines) < 2:
            continue
        if lines[0].strip().isdigit():
            lines = lines[1:]
        if not lines:
            continue
        match = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)", lines[0])
        if not match:
            continue
        start = (
            int(match.group(1)) * 3600
            + int(match.group(2)) * 60
            + int(match.group(3))
            + int(match.group(4)) / 1000.0
        )
        body = " ".join(SRT_TAG.sub("", line).strip() for line in lines[1:]).strip()
        if body:
            blocks.append({"start": round(start, 2), "end": round(start, 2), "text": body})
    return blocks


def cmd_subs(args):
    """Extract an embedded subtitle track as text — exact, no OCR involved."""
    import av

    path = require_file(args.path)
    container = open_container(path)
    try:
        streams = list(container.streams.subtitles)
        info = [
            {
                "index": stream.index,
                "codec": stream.codec_context.name,
                "language": getattr(stream.metadata, "get", lambda _k, _d=None: None)("language"),
            }
            for stream in streams
        ]
    finally:
        container.close()

    if not streams:
        fail(
            "这个文件没有内嵌字幕轨",
            10,
            hint="改用 ocr（硬字幕/画面文字）或 audio_transcribe（听写）。",
        )

    outdir = resolve_outdir(path, args.outdir)
    os.makedirs(outdir, exist_ok=True)

    # `--stream` is the container stream number that `audio_probe` reports, so
    # `0:<index>` is the right mapping. It used to be `0:s:<n>` (the n-th
    # subtitle track), which meant a caller who trusted probe got
    # "Stream map matches no streams" for any file whose subtitles were not the
    # first few streams.
    chosen = info[0]["index"] if args.stream is None else args.stream
    selected = next((entry for entry in info if entry["index"] == chosen), None)
    if selected is None:
        fail(
            "没有 %s 号字幕流" % chosen,
            10,
            streams=info,
            hint="stream 要传 audio_probe 的 subtitle_streams[].index；可用值：%s"
            % ", ".join(str(entry["index"]) for entry in info),
        )
    if selected["codec"] in BITMAP_SUBS:
        fail(
            "这条字幕是图形字幕（%s），不是文本" % selected["codec"],
            10,
            streams=info,
            hint="图形字幕只能 OCR：改用 ocr --region bottom。",
        )

    temp_srt = os.path.join(outdir, "_subs_%d_%d.srt" % (os.getpid(), chosen))
    try:
        run_ffmpeg(["-i", path, "-map", "0:%d" % chosen, "-c:s", "srt", temp_srt])
        with open(temp_srt, encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
    finally:
        if os.path.exists(temp_srt):
            os.unlink(temp_srt)

    blocks = parse_srt(raw)
    if not blocks:
        fail(
            "字幕轨是空的，可能是图形字幕（PGS/VobSub）",
            10,
            streams=info,
            hint="图形字幕需要 OCR：改用 ocr --region bottom。",
        )

    text = "\n".join("[%s] %s" % (stamp(block["start"]), block["text"]) for block in blocks)
    target = artifact_path(outdir, safe_base(path), ".subtitle.md", path)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("# 字幕：%s\n\n- 来源：%s\n- 条数：%d\n- 字符：%d\n\n## 正文\n\n%s\n" % (
            os.path.basename(path), os.path.abspath(path), len(blocks), len(text), text))

    emit(
        {
            "ok": True,
            "path": path,
            "streams": info,
            "stream": chosen,
            "blocks": len(blocks),
            "chars": len(text),
            "subtitle_path": os.path.abspath(target),
            "preview": text[:1200],
            "source": "embedded-track",
            "hint": "这是精确文本（字幕轨原文），可以直接当转写的校对基准。",
        }
    )


def ocr_targets(duration, interval, max_frames, budget, cost_per_frame):
    """Pick sample timestamps that cover the WHOLE file.

    The old code did `count = min(int(duration / interval) + 1, max_frames)`,
    which silently stopped at the cap: a 43-minute video at the default 2s
    interval was scanned for its first ten minutes and the rest was reported as
    "no text". Coverage wins over density here — the interval widens until the
    samples fit both the frame cap and the time budget, and the caller reports
    the interval it actually used.
    """
    interval = max(0.5, float(interval))
    natural = int(duration / interval) + 1
    affordable = max_frames
    if cost_per_frame > 0:
        affordable = int(max(1.0, budget) / max(cost_per_frame, 0.05))
    count = max(1, min(natural, max_frames, max(1, affordable)))
    if count >= natural:
        return [round(interval * i, 2) for i in range(natural) if interval * i < duration], interval
    step = duration / count
    return [round(step * i, 2) for i in range(count)], round(step, 2)


def cmd_ocr(args):
    """OCR a video's on-screen text (hardsubs, slides, UI) into timed blocks."""
    path = require_file(args.path)
    outdir = args.outdir or os.path.join(os.getcwd(), ".dsh-hearing", "out")
    os.makedirs(outdir, exist_ok=True)

    container = open_container(path)
    try:
        duration = float(container.duration) / 1_000_000 if container.duration else 0.0
    finally:
        container.close()
    if duration <= 0:
        fail("读不到时长，无法按区间抽帧", 7)

    requested_interval = max(0.5, float(args.interval))
    budget = max(30.0, float(args.budget))
    started = time.time()

    targets = None
    skipped_past_end = 0
    if args.times:
        targets, skipped_past_end, ignored_negative = parse_time_list(args.times, duration, limit=args.max_frames)
        targets = require_targets(targets, skipped_past_end, ignored_negative, duration)

    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:  # noqa: BLE001
        fail("OCR 引擎不可用：%s" % exc, 13, hint="运行 setup.ps1 安装 rapidocr-onnxruntime。")

    engine = RapidOCR()
    container = open_container(path)
    blocks = []
    skipped_repeats = 0
    stopped_early = False
    effective_interval = None
    covered_until = 0.0
    scanned_frames = 0
    try:
        if not container.streams.video:
            fail("没有视频流", 7)
        stream = container.streams.video[0]

        if targets is None:
            # Learn this machine's per-frame cost from one mid-file frame, then
            # spread the budget over the whole duration instead of truncating.
            probe, _ = grab_frame(container, stream, duration / 2.0)
            cost = max(time.time() - started, 0.05)
            targets, effective_interval = ocr_targets(
                duration, requested_interval, args.max_frames, budget, cost
            )

        import numpy as np

        # The first estimate can be far off — an AV1 seek near one keyframe is
        # cheap, a seek across the file is not. So instead of trusting it, thin
        # the remaining schedule whenever the frames actually cost more than
        # planned: coverage of the whole file beats density, and a run that
        # silently stops at frame 26 of 120 is the bug this replaces.
        plan = list(targets)
        index = 0
        scanned = 0
        average_cost = 0.0
        last_key = None
        while index < len(plan):
            if time.time() - started > budget:
                stopped_early = index < len(plan)
                break
            target = plan[index]
            begin = time.time()
            frame, actual = grab_frame(container, stream, target)
            index += 1
            scanned += 1
            if frame is None:
                continue
            image = frame.to_image()
            if args.region == "bottom":
                width, height = image.size
                image = image.crop((0, int(height * 0.68), width, height))
            elif args.region == "top":
                width, height = image.size
                image = image.crop((0, 0, width, int(height * 0.32)))
            # OCR wants a bitmap; upscaling small crops materially helps CJK.
            if image.width < 900:
                ratio = 900.0 / image.width
                image = image.resize((900, max(1, int(image.height * ratio))))

            result, _elapse = engine(np.array(image))
            lines = [item[1].strip() for item in (result or []) if item and item[1].strip()]
            text = " ".join(lines).strip()
            covered_until = max(covered_until, actual)

            cost = time.time() - begin
            average_cost = cost if average_cost <= 0 else average_cost * 0.7 + cost * 0.3
            left = len(plan) - index
            remaining = budget - (time.time() - started)
            if left > 1 and average_cost > 0 and remaining < average_cost * left:
                slots = max(1, int(remaining / average_cost))
                if slots < left:
                    span = duration - plan[index - 1]
                    if span > 1:
                        # End on the last second of the file: dropping the tail
                        # each time the plan is thinned is how coverage kept
                        # shrinking to 73% of the video.
                        plan = plan[:index] + [
                            round(min(duration - 0.5, plan[index - 1] + span * (i + 1) / slots), 2)
                            for i in range(slots)
                        ]

            if not text:
                skipped_repeats += 1
                continue
            key = re.sub(r"\s+", "", text)
            if key == last_key:
                skipped_repeats += 1
                continue
            last_key = key
            blocks.append({"start": round(actual, 2), "end": round(actual, 2), "text": text})

        scanned_frames = scanned
        if effective_interval is not None and plan:
            effective_interval = round(duration / max(1, len(plan)), 2)
    finally:
        container.close()

    if not blocks:
        fail(
            "没有识别到文字",
            14,
            frames=scanned_frames,
            hint="换 region=full 重试，或调小 interval；也可能是画面里确实没有文字。",
        )

    text = "\n".join("[%s] %s" % (stamp(block["start"]), block["text"]) for block in blocks)
    target = artifact_path(outdir, safe_base(path), ".ocr.md", path)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(
            "# 画面文字（OCR）：%s\n\n- 来源：%s\n- 视频时长：%s\n- 采样帧：%d（覆盖到 %s）\n"
            "- 实际间隔：%s\n- 有效块：%d\n- region：%s\n\n## 正文\n\n%s\n"
            % (
                os.path.basename(path),
                os.path.abspath(path),
                human_duration(duration),
                scanned_frames,
                stamp(covered_until),
                ("%.1fs" % effective_interval) if effective_interval else "按 times",
                len(blocks),
                args.region,
                text,
            )
        )

    hint = "OCR 不是逐字可靠：专有名词以字幕轨或画面原文为准，不要用 OCR 结果改写字幕。"
    if stopped_early:
        hint = "时间预算用完，只扫到 %s（全片 %s）；用 times 指定后半段再跑一次。%s" % (
            stamp(covered_until), human_duration(duration), hint,
        )
    elif effective_interval and effective_interval > requested_interval * 1.05:
        hint = "为覆盖全片，采样间隔从 %.1fs 放宽到 %.1fs。%s" % (
            requested_interval, effective_interval, hint,
        )

    emit(
        {
            "ok": True,
            "path": path,
            "frames_scanned": scanned_frames,
            "blocks": len(blocks),
            "skipped_repeats": skipped_repeats,
            "region": args.region,
            "chars": len(text),
            "ocr_path": os.path.abspath(target),
            "preview": text[:1200],
            "source": "ocr",
            "sampling": {
                "duration_s": round(duration, 2),
                "interval_requested_s": requested_interval,
                "interval_effective_s": effective_interval,
                "covered_until_s": round(covered_until, 2),
                "stopped_early": stopped_early,
                "skipped_past_end": skipped_past_end,
                "max_frames": args.max_frames,
            },
            "hint": hint,
        }
    )


PRIVATE_HOST = re.compile(
    r"^(localhost|127\.|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|0\.0\.0\.0|\[?::1\]?$)",
    re.I,
)


def resolve_host_addresses(host, port):
    """Every A/AAAA address `host` resolves to, or [] when it does not resolve."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return []
    return sorted({info[4][0] for info in infos})


def is_public_address(text):
    """False for loopback, private, link-local, CGNAT, ULA and other special ranges.

    `ipaddress.is_global` is the single predicate that matches the IANA
    special-purpose registry, so there is no hand-maintained CIDR list to drift.
    An IPv4-mapped IPv6 address is judged by its IPv4 half (that is the shape
    `http://[::ffff:127.0.0.1]/` arrives in).
    """
    address = text.split("%")[0]  # drop an IPv6 zone id
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global


def assert_public_target(host, port):
    """Refuse a URL whose host is — or resolves to — anything but a public address.

    The old check was a string regex, so `[::ffff:127.0.0.1]`, decimal
    `2130706433`, `fc00::/7`, `100.64/10` and any name pointing at the LAN
    walked straight through. Resolving first and judging every address closes
    those: a name resolving to several addresses is refused if ANY of them is
    non-public. A DNS answer can still change between this check and yt-dlp's
    own lookup, which is the residual rebinding risk; the download stays limited
    to one user-supplied URL.
    """
    if PRIVATE_HOST.match(host):
        fail("拒绝本机/内网地址：%s" % host, 11)
    addresses = resolve_host_addresses(host, port)
    if not addresses:
        fail("解析不到这个主机：%s" % host, 11, hint="检查链接拼写，或本机 DNS。")
    blocked = [address for address in addresses if not is_public_address(address)]
    if blocked:
        fail(
            "拒绝本机/内网地址：%s（解析到 %s）" % (host, ", ".join(blocked)),
            11,
            hint="media_fetch 只接受公网地址；本机文件请直接用路径工具读。",
        )

# yt-dlp names each separate DASH stream "<title>.f<format_id>.<ext>".
PART_SUFFIX = re.compile(r"\.f\d+$")
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".avi"}
AUDIO_EXT = {".m4a", ".aac", ".opus", ".mp3", ".ogg", ".webm"}
# The stated ceiling for one download, enforced on the finished file.
MAX_FETCH_BYTES = 2 * 1024 * 1024 * 1024


def merge_parts(parts):
    """Merge separately downloaded video and audio streams with ffmpeg.

    yt-dlp normally merges DASH streams itself. When its ffmpeg lookup fails it
    keeps the two halves and reports success, so the caller must be able to
    finish the job. Returns the merged path, or None.
    """
    videos = [p for p in parts if os.path.splitext(p)[1].lower() in VIDEO_EXT]
    audios = [p for p in parts if os.path.splitext(p)[1].lower() in AUDIO_EXT]
    if not videos or not audios:
        return None
    video = max(videos, key=os.path.getsize)
    # A WebM audio-only stream shares its extension with the video half, so the
    # two lists can overlap; never pair a file with itself.
    audio_candidates = [p for p in audios if p != video]
    if not audio_candidates:
        return None
    audio = max(audio_candidates, key=os.path.getsize)
    stem = PART_SUFFIX.sub("", os.path.splitext(os.path.basename(video))[0])
    folder = os.path.dirname(video)
    ffmpeg = ffmpeg_exe()
    for ext in ("mp4", "mkv"):
        target = os.path.join(folder, "%s.%s" % (stem, ext))
        if os.path.exists(target):
            continue
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y",
             "-i", video, "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
             "-c", "copy", target],
            capture_output=True,
            timeout=900,
        )
        if proc.returncode == 0 and os.path.isfile(target):
            for part in (video, audio):
                try:
                    os.unlink(part)
                except OSError:
                    pass
            return target
    return None


def cmd_fetch(args):
    """Download a user-supplied media URL into the workspace."""
    from urllib.parse import urlparse

    url = (args.url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        fail("只支持 http/https 链接", 11)
    host = (parsed.hostname or "").lower()
    if not host or host.endswith(".local"):
        fail("拒绝本机/内网地址：%s" % host, 11)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    assert_public_target(host, port)

    outdir = args.outdir or os.path.join(os.getcwd(), ".dsh-hearing", "in")
    os.makedirs(outdir, exist_ok=True)
    # Resolve the binary *file*, not its directory: imageio-ffmpeg ships a
    # versioned name (ffmpeg-win-x86_64-v7.1.exe) that yt-dlp's directory scan
    # does not recognise, which silently turned every DASH download into two
    # unmerged files.
    ffmpeg = ffmpeg_exe()
    fmt = "ba/b" if args.audio_only else "bv*+ba/b"
    command = [
        sys.executable, "-m", "yt_dlp",
        "-f", fmt,
        "--merge-output-format", "mp4/mkv",
        "--no-playlist",
        "--no-progress",
        "--newline",
        "--socket-timeout", "30",
        "--max-filesize", "2048M",
        "--ffmpeg-location", ffmpeg,
        "--print", "after_move:filepath",
        "-o", os.path.join(outdir, "%(title).80s [%(id)s].%(ext)s"),
        url,
    ]
    before = {name for name in os.listdir(outdir)}
    try:
        proc = subprocess.run(command, capture_output=True, timeout=args.timeout)
    except subprocess.TimeoutExpired:
        fail("下载超时（%ds）" % args.timeout, 12)

    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-1200:]
        fail("下载失败：%s" % detail, 12)

    lines = [line.strip() for line in proc.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    target = next((line for line in reversed(lines) if os.path.isfile(line)), "")
    if not target:
        # --print gives us nothing when yt-dlp could not finish the merge. Confine
        # the fallback to files this call created, then merge them ourselves.
        created = [
            os.path.join(outdir, name)
            for name in sorted(os.listdir(outdir))
            if name not in before and os.path.isfile(os.path.join(outdir, name))
        ]
        if len(created) == 1:
            target = created[0]
        elif created:
            target = merge_parts(created) or ""
    if not target or not os.path.isfile(target):
        fail("下载完成但找不到输出文件", 12, tail="\n".join(lines[-5:]))

    # `--max-filesize` only constrains single streams of known size, so a DASH
    # pair (or an unknown-length stream) could still cross the cap. Enforce it
    # on the finished file, which is the number the caller cares about.
    size_bytes = os.path.getsize(target)
    if size_bytes > MAX_FETCH_BYTES:
        try:
            os.unlink(target)
        except OSError:
            pass
        fail(
            "下载超过 2 GB 上限，已删除：%s" % os.path.basename(target),
            12,
            size_bytes=size_bytes,
        )

    emit(
        {
            "ok": True,
            "url": url,
            "path": os.path.abspath(target),
            "name": os.path.basename(target),
            "size_bytes": size_bytes,
            "audio_only": bool(args.audio_only),
            "hint": "接着用 audio_probe 看构成；有字幕轨就 subtitle_extract，否则 audio_transcribe。",
        }
    )


def main():
    """Dispatch the requested verb."""
    parser = argparse.ArgumentParser(prog="ears.py", description="dsh-hearing sidecar")
    sub = parser.add_subparsers(dest="verb", required=True)

    probe = sub.add_parser("probe")
    probe.add_argument("--path", required=True)
    probe.set_defaults(func=cmd_probe)

    transcribe = sub.add_parser("transcribe")
    transcribe.add_argument("--path", required=True)
    transcribe.add_argument("--language", default="auto")
    transcribe.add_argument("--model", default="small")
    transcribe.add_argument("--prompt", default=None)
    transcribe.add_argument("--outdir", default=None)
    transcribe.set_defaults(func=cmd_transcribe)

    frames = sub.add_parser("frames")
    frames.add_argument("--path", required=True)
    frames.add_argument("--count", type=int, default=6)
    frames.add_argument("--times", default=None)
    frames.add_argument("--layout", default="separate", choices=["separate", "grid"])
    frames.add_argument("--mode", default="interval", choices=["interval", "scene"])
    frames.add_argument("--scene-step", type=float, default=1.0)
    frames.add_argument("--scene-threshold", type=float, default=0.12)
    frames.add_argument("--outdir", default=None)
    frames.set_defaults(func=cmd_frames)

    subs = sub.add_parser("subs")
    subs.add_argument("--path", required=True)
    subs.add_argument("--stream", type=int, default=None)
    subs.add_argument("--outdir", default=None)
    subs.set_defaults(func=cmd_subs)

    ocr = sub.add_parser("ocr")
    ocr.add_argument("--path", required=True)
    ocr.add_argument("--region", default="bottom", choices=["bottom", "top", "full"])
    ocr.add_argument("--interval", type=float, default=2.0)
    ocr.add_argument("--max-frames", type=int, default=300)
    ocr.add_argument("--budget", type=float, default=720.0)
    ocr.add_argument("--times", default=None)
    ocr.add_argument("--outdir", default=None)
    ocr.set_defaults(func=cmd_ocr)

    fetch = sub.add_parser("fetch")
    fetch.add_argument("--url", required=True)
    fetch.add_argument("--audio-only", action="store_true")
    fetch.add_argument("--timeout", type=int, default=1800)
    fetch.add_argument("--outdir", default=None)
    fetch.set_defaults(func=cmd_fetch)

    args = parser.parse_args()
    if args.verb in ("frames", "ocr") and args.times:
        args.times = [part for part in args.times.split(",") if part.strip()]
    try:
        args.func(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - surface the traceback to the host
        sys.stderr.write(
            json.dumps(
                {"error": "%s: %s" % (type(exc).__name__, exc), "trace": traceback.format_exc()[-2000:]},
                ensure_ascii=False,
            )
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
