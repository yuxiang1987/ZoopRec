"""Render and verify a 1080p/30 sample from the V01 synchronization fixture."""

import argparse
from bisect import bisect_right
import csv
from errno import EINVAL, EPIPE
import json
from pathlib import Path
import platform
import struct
import subprocess
from time import perf_counter

import numpy as np
from PIL import Image, ImageDraw


WIDTH, HEIGHT, FPS, SECONDS = 1920, 1080, 30, 30
RATE, CHANNELS = 48_000, 2
MARKERS = (("START", 2_259_400, 1000), ("END", 27_075_526, 1550))
HARDWARE = {
    "d3d12": (["-init_hw_device", "d3d12va=gpu", "-filter_hw_device", "gpu"],
              "h264_d3d12va",
              ["-vf", "format=nv12,hwupload", "-bf", "0", "-g", "1",
               "-async_depth", "1", "-b:v", "6M"]),
    "nvenc": ([], "h264_nvenc", ["-pix_fmt", "yuv420p", "-b:v", "6M"]),
}
SOFTWARE = ([], "libx264", ["-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18"])


def table(path):
    with path.open(newline="") as file:
        return list(csv.DictReader(file))


def output_us(index):
    return index * 1_000_000 // FPS


class Composition:
    def __init__(self, source):
        self.source = source
        self.frames = [(int(row["pts_us"]), int(row["offset_bytes"]),
                        int(row["width"]), int(row["height"]))
                       for row in table(source / "frames.csv")]
        self.times = [frame[0] for frame in self.frames]
        if self.times != sorted(self.times) or any(pts not in self.times for _, pts, _ in MARKERS):
            raise ValueError("Expected ordered PTS and the V01 automation sync fixture")
        self.clicks = [(int(row["pts_us"]), float(row["x"]), float(row["y"]))
                       for row in table(source / "clicks.csv")]
        if len(self.clicks) != 2:
            raise ValueError("The V03 fixture must contain both reference clicks")

    def frame(self, stream, index):
        time = output_us(index)
        source_index = bisect_right(self.times, time) - 1
        canvas = Image.new("RGB", (WIDTH, HEIGHT))
        if source_index < 0:
            return canvas, None, None

        pts, offset, width, height = self.frames[source_index]
        stream.seek(offset)
        pixels = stream.read(width * height * 4)
        image = Image.frombytes("RGB", (width, height), pixels, "raw", "BGRX")
        scale = min(WIDTH / width, HEIGHT / height)
        size = (round(width * scale), round(height * scale))
        origin = ((WIDTH - size[0]) // 2, (HEIGHT - size[1]) // 2)
        crop = None
        focus = None
        for click, x, y in self.clicks:
            if click <= time < click + 1_000_000:
                crop_width, crop_height = width / 1.25, height / 1.25
                left = max(0, min(x * width - crop_width / 2, width - crop_width))
                top = max(0, min(y * height - crop_height / 2, height - crop_height))
                crop = (left, top, left + crop_width, top + crop_height)
                focus = (round(origin[0] + (x * width - left) * size[0] / crop_width),
                         round(origin[1] + (y * height - top) * size[1] / crop_height))
        canvas.paste(image.resize(size, Image.Resampling.BILINEAR, box=crop), origin)
        return canvas, pts, focus


def align_microphone(source):
    fmt = (source / "audio-format.bin").read_bytes()
    # WAVE_FORMAT_EXTENSIBLE, IEEE float subtype, 48 kHz stereo.
    if (struct.unpack_from("<HHIIHH", fmt), fmt[24:28]) != (
        (0xFFFE, CHANNELS, RATE, RATE * 8, 8, 32), b"\x03\x00\x00\x00"
    ):
        raise ValueError("Expected the fixture's stereo float32 microphone format")
    data = np.fromfile(source / "audio.pcm", dtype="<f4").reshape(-1, CHANNELS)
    packets = table(source / "audio-packets.csv")
    positions, timestamps = [], []
    first_position = int(packets[0]["device_position"])
    cursor = 0
    for number, packet in enumerate(packets):
        position = int(packet["device_position"]) - first_position
        if int(packet["offset_bytes"]) != cursor * 8 or position != cursor:
            raise ValueError("V03 probe expects contiguous microphone data and device positions")
        cursor += int(packet["frames"])
        flags = int(packet["flags"])
        if flags and (number != 0 or flags != 1):
            raise ValueError("Unexpected discontinuity or invalid timestamp in the V03 fixture")
        if not flags:
            positions.append(position)
            timestamps.append(int(packet["pts_us"]))
    if cursor != len(data):
        raise ValueError("Microphone index length does not match PCM")
    slope, intercept = np.polyfit(positions, timestamps, 1)
    mapped = (np.arange(RATE * SECONDS) * 1_000_000 / RATE - intercept) / slope
    aligned = np.column_stack([
        np.interp(mapped, np.arange(len(data)), data[:, channel], left=0, right=0)
        for channel in range(CHANNELS)
    ]).astype("<f4")
    residual = np.asarray(timestamps) - (np.asarray(positions) * slope + intercept)
    return aligned, {"startUs": float(intercept), "deviceRateHz": float(1_000_000 / slope),
                     "maxPacketResidualUs": float(np.max(np.abs(residual))),
                     "initialDiscontinuity": bool(int(packets[0]["flags"]))}


def encode(composition, audio, directory, options):
    setup, name, encoder = options
    pending = directory / (name + ".pending.mp4")
    log = directory / (name + ".log")
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "verbose", *setup,
        "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", f"{WIDTH}x{HEIGHT}",
        "-framerate", str(FPS), "-i", "pipe:0", "-f", "f32le", "-ar", str(RATE),
        "-ac", str(CHANNELS), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", name, *encoder, "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
        str(pending),
    ]
    start = perf_counter()
    fed = 0
    with log.open("wb") as stderr, (composition.source / "video.bgra").open("rb") as video:
        stderr.write((subprocess.list2cmdline(command) + "\n").encode())
        stderr.flush()
        with subprocess.Popen(command, stdin=subprocess.PIPE, stderr=stderr) as process:
            pipe_error = None
            try:
                try:
                    for index in range(FPS * SECONDS):
                        canvas, _, _ = composition.frame(video, index)
                        process.stdin.write(canvas.tobytes())
                        fed += 1
                finally:
                    process.stdin.close()
            except OSError as error:
                # Windows may return EINVAL when an encoder closes the read end.
                if error.errno not in (EPIPE, EINVAL):
                    raise
                pipe_error = error
            code = process.wait()
    if code == 0 and pipe_error:
        raise pipe_error
    info = {"encoder": name, "exitCode": code, "framesFed": fed,
            "wallSeconds": round(perf_counter() - start, 3), "log": log.name}
    if code != 0:
        pending.unlink(missing_ok=True)
        return None, info
    if fed != FPS * SECONDS:
        raise RuntimeError("Encoder exited before receiving all video frames")
    return pending, info


def ffmpeg_output(*arguments):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *arguments])


def measure_tone(audio, visual_us, frequency):
    # 10 ms window at 1 ms hops. Measure each channel before combining their power.
    anchor = round(visual_us * RATE / 1_000_000)
    width, hop = RATE // 100, RATE // 1000
    offsets = np.arange(-100, 280) * hop
    kernel = np.hanning(width) * np.exp(-2j * np.pi * frequency * np.arange(width) / RATE)
    band = np.array([
        np.linalg.norm(kernel @ audio[anchor + offset:anchor + offset + width])
        for offset in offsets
    ])
    floor = np.median(band[:50])
    peak = np.max(band)
    if peak < max(3 * floor, 0.001):
        raise ValueError(f"No clear {frequency} Hz tone near {visual_us} us")
    hits = band > floor + 0.15 * (peak - floor)
    sustained = np.flatnonzero(hits[:-2] & hits[1:-1] & hits[2:])
    if len(sustained):
        return round((anchor + offsets[sustained[0]] + width / 2) * 1_000_000 / RATE)
    raise ValueError(f"No sustained {frequency} Hz tone near {visual_us} us")


def check_video(path, composition, directory, source_audio):
    streams = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path),
    ]))
    video, audio = streams["streams"]
    assert (video["codec_name"], video["width"], video["height"], video["avg_frame_rate"],
            int(video["nb_frames"])) == ("h264", WIDTH, HEIGHT, "30/1", FPS * SECONDS)
    assert (audio["codec_name"], int(audio["sample_rate"]), audio["channels"]) == (
        "aac", RATE, CHANNELS)
    assert abs(float(audio["duration"]) - SECONDS) < 0.025
    assert float(video["start_time"]) == float(audio["start_time"]) == 0
    ffmpeg_output("-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
    decoded_audio = np.frombuffer(ffmpeg_output(
        "-i", str(path), "-map", "0:a:0", "-f", "f32le", "-"
    ), dtype="<f4").reshape(-1, CHANNELS)

    marker_results = []
    indices = {}
    selected_pts = [([-1] + composition.times)[bisect_right(composition.times, output_us(index))]
                    for index in range(FPS * SECONDS)]
    for name, pts, frequency in MARKERS:
        index = next(i for i, selected in enumerate(selected_pts)
                     if output_us(i) >= pts and selected >= pts)
        indices[index - 1] = f"Before {name}"
        indices[index] = name
        source_tone = measure_tone(source_audio, pts, frequency)
        export_tone = measure_tone(decoded_audio, pts, frequency)
        marker_results.append({
            "marker": name, "frequencyHz": frequency, "sourceVisualUs": pts,
            "outputVisualUs": output_us(index), "sourceToneUs": source_tone,
            "outputToneUs": export_tone, "sourceOffsetUs": source_tone - pts,
            "outputOffsetUs": export_tone - output_us(index),
            "addedOffsetUs": export_tone - output_us(index) - (source_tone - pts),
        })
    clicks = []
    for number, (pts, _, _) in enumerate(composition.clicks, start=1):
        index = next(i for i, selected in enumerate(selected_pts)
                     if output_us(i) >= pts and selected >= pts)
        indices[index] = f"Click {number}"
        clicks.append({"click": number, "sourceClickUs": pts, "outputFrameUs": output_us(index),
                       "frameSourcePtsUs": selected_pts[index],
                       "clickToOutputFrameUs": output_us(index) - pts})
    ordered = sorted(indices)
    select = "+".join(f"eq(n\\,{index})" for index in ordered)
    decoded = ffmpeg_output("-i", str(path), "-an", "-vf", f"select={select}",
                            "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
                            "-f", "rawvideo", "-")
    frame_bytes = WIDTH * HEIGHT * 3
    assert len(decoded) == len(ordered) * frame_bytes

    comparison = []
    sheet = Image.new("RGB", (960, 292 * len(ordered)), "#eeeeee")
    draw = ImageDraw.Draw(sheet)
    with (composition.source / "video.bgra").open("rb") as stream:
        for row, index in enumerate(ordered):
            reference, pts, focus = composition.frame(stream, index)
            exported = Image.frombytes("RGB", (WIDTH, HEIGHT),
                                       decoded[row * frame_bytes:(row + 1) * frame_bytes])
            before, after = np.asarray(reference), np.asarray(exported)
            mae = float(np.abs(before.astype(np.int16) - after).mean())
            result = {"sample": indices[index], "timeUs": output_us(index), "sourcePtsUs": pts,
                      "rgbMae": mae}
            if focus:
                x, y = focus
                patch = before[y-24:y+24, x-24:x+24].astype(np.int16)
                assert patch.size and patch.std() > 5
                _, dx, dy = min(
                    (float(np.abs(patch - after[y+dy-24:y+dy+24, x+dx-24:x+dx+24]).mean()),
                     dx, dy)
                    for dx in range(-4, 5) for dy in range(-4, 5)
                )
                result.update({"focus": focus, "featureOffsetPx": [dx, dy]})
                assert max(abs(dx), abs(dy)) <= 2
            comparison.append(result)
            draw.text((8, row * 292 + 6),
                      f"{indices[index]}  {output_us(index) / 1_000_000:.3f}s"
                      "  |  Preview reference (left) / Decoded MP4 (right)", fill="black")
            for column, image in enumerate((reference, exported)):
                sheet.paste(image.resize((480, 270)), (column * 480, row * 292 + 22))
    sheet.save(directory / "comparison.png")
    (directory / "ffprobe.json").write_text(json.dumps(streams, indent=2), encoding="utf-8")
    return {"duration": float(streams["format"]["duration"]), "frames": int(video["nb_frames"]),
            "comparison": comparison, "clicks": clicks, "markers": marker_results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--hardware", choices=HARDWARE, default="d3d12")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without optimization so measurement assertions execute")
    composition = Composition(args.source)
    microphone, clock = align_microphone(args.source)
    args.output.mkdir(parents=True)
    staged_audio = args.output / "aligned.f32"
    attempts = []
    try:
        microphone.tofile(staged_audio)
        pending, attempt = encode(composition, staged_audio, args.output, HARDWARE[args.hardware])
        attempts.append(attempt)
        if pending is None:
            pending, attempt = encode(composition, staged_audio, args.output, SOFTWARE)
            attempts.append(attempt)
        if pending is None:
            raise RuntimeError(f"Both encoder attempts failed. See logs in {args.output}")
        media = check_video(pending, composition, args.output, microphone)
        pending.replace(args.output / "sample.mp4")
    finally:
        staged_audio.unlink(missing_ok=True)
    evidence = {
        "platform": platform.platform(), "python": platform.python_version(),
        "ffmpeg": subprocess.check_output(["ffmpeg", "-version"], text=True).splitlines()[0],
        "source": args.source.as_posix(), "microphoneClock": clock,
        "attempts": attempts, "media": media,
    }
    result = json.dumps(evidence, indent=2)
    (args.output / "report.json").write_text(result + "\n", encoding="utf-8")
    print(result)


if __name__ == "__main__":
    main()
