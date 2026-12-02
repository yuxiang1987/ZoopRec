"""Check V01 source indexes and extract frames and a listenable microphone track."""

import argparse
from bisect import bisect_left, bisect_right
import csv
from pathlib import Path
import shutil
import struct


def rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def check_index(index, sizes, source):
    offset = 0
    for row, size in zip(index, sizes):
        if size <= 0 or int(row["offset_bytes"]) != offset:
            raise ValueError(f"{source.name}: invalid bytes or offset at {offset}")
        offset += size
    if offset == 0 or offset != source.stat().st_size:
        raise ValueError(f"{source.name}: indexed {offset} bytes, found {source.stat().st_size}")


def write_wave(source, dest, fmt, align):
    size = source.stat().st_size
    fact = b"fact" + struct.pack("<II", 4, size // align)
    header = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt + bytes(len(fmt) % 2) + fact
    header += b"data" + struct.pack("<I", size)
    with source.open("rb") as pcm, dest.open("wb") as wave:
        wave.write(b"RIFF" + struct.pack("<I", len(header) + size + size % 2) + header)
        shutil.copyfileobj(pcm, wave)
        wave.write(bytes(size % 2))


def write_frame(source, dest, frame, click=None):
    width, height = int(frame["width"]), int(frame["height"])
    size = width * height * 4
    with source.open("rb") as video:
        video.seek(int(frame["offset_bytes"]))
        pixels = bytearray(video.read(size))
    if len(pixels) != size:
        raise ValueError(f"{source.name}: incomplete frame")
    if click:
        x = int(click["screen_x"]) - int(click["left"])
        y = int(click["screen_y"]) - int(click["top"])
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("Click cannot be mapped inside the selected source frame.")
        for dx, dy in [(n, 0) for n in range(-12, 13)] + [(0, n) for n in range(-12, 13)]:
            if 0 <= x + dx < width and 0 <= y + dy < height:
                pixel = ((y + dy) * width + x + dx) * 4
                pixels[pixel:pixel + 4] = b"\x00\x00\xff\xff"
    header = struct.pack("<2sIHHI", b"BM", size + 54, 0, 0, 54)
    header += struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, size, 0, 0, 0, 0)
    with dest.open("wb") as bmp:
        bmp.write(header)
        bmp.write(pixels)


def inspect(root, extract, sync):
    session = dict(line.split("=", 1) for line in (root / "session.txt").read_text().splitlines())
    frames = rows(root / "frames.csv")
    packets = rows(root / "audio-packets.csv")
    clicks = rows(root / "clicks.csv")
    geometry = rows(root / "geometry.csv")
    fmt = (root / "audio-format.bin").read_bytes()
    sample_rate, _, align = struct.unpack_from("<IIH", fmt, 4)
    video, pcm = root / "video.bgra", root / "audio.pcm"
    check_index(frames, (int(row["width"]) * int(row["height"]) * 4 for row in frames), video)
    check_index(packets, (int(row["frames"]) * align for row in packets), pcm)
    times = [int(frame["pts_us"]) for frame in frames]
    if any(a > b for a, b in zip(times, times[1:])):
        raise ValueError("Frame PTS must not move backward.")
    repeated_pts = sum(a == b for a, b in zip(times, times[1:]))
    if len(frames) != int(session["frame_count"]) or len(clicks) != int(session["click_count"]):
        raise ValueError("Session counts disagree with indexes.")
    if not geometry or session["click_buffer_error"] != "0":
        raise ValueError("Window geometry or click collection is incomplete.")

    evidence = root / "review"
    evidence.mkdir(exist_ok=True)
    write_wave(pcm, evidence / "microphone.wav", fmt, align)
    print(f"{len(frames)} frames, {len(packets)} audio packets, {len(clicks)} clicks")
    print(f"Repeated frame timestamps: {repeated_pts}")
    print(f"Observed DPI: {', '.join(dict.fromkeys(row['dpi'] for row in geometry))}")
    print(f"Known discarded frames: {session['known_discarded_frames']}, "
          f"cursor exclusion setting: {session['cursor_excluded']}")
    print(f"Audio discontinuity packets: {sum(bool(int(row['flags']) & 1) for row in packets)}, "
          f"invalid timestamp packets: {sum(not row['pts_us'] for row in packets)}")
    for number, click in enumerate(clicks, 1):
        pts = int(click["pts_us"])
        after = bisect_left(times, pts)
        for label, index in (("before", after - 1), ("after", after)):
            if not 0 <= index < len(frames):
                print(f"Click {number}: no {label} frame.")
                continue
            frame = frames[index]
            same_size = (
                int(frame["width"]) == int(click["right"]) - int(click["left"])
                and int(frame["height"]) == int(click["bottom"]) - int(click["top"])
            )
            dest = evidence / f"click-{number}-{label}.bmp"
            write_frame(video, dest, frame, click if same_size else None)
            print(f"Click {number} {label}: frame {index}, delta {(times[index] - pts) / 1000:+.3f} ms, "
                  f"{click['dpi']} DPI, overlay {'drawn' if same_size else 'omitted (size mismatch)'}")
    for index in extract:
        if not 0 <= index < len(frames):
            raise ValueError(f"Frame index {index} is out of range.")
        write_frame(video, evidence / f"frame-{index}.bmp", frames[index])
        print(f"Frame {index}: {times[index]} us")

    starts = [int(row["offset_bytes"]) // align for row in packets]
    for index, sample in sync:
        if not (0 <= index < len(frames) and 0 <= sample < pcm.stat().st_size // align):
            raise ValueError("Sync frame or WAV sample index is out of range.")
        packet_index = bisect_right(starts, sample) - 1
        packet = packets[packet_index]
        if not packet["pts_us"] or int(packet["flags"]) & 2:
            raise ValueError("Selected audio sample is in a silent or invalid-timestamp packet.")
        audio_us = int(packet["pts_us"]) + round((sample - starts[packet_index]) * 1_000_000 / sample_rate)
        print(f"Sync frame {index}, WAV sample {sample}: visual {times[index]} us, "
              f"audio {audio_us} us, visual minus audio {(times[index] - audio_us) / 1000:+.3f} ms")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--frame", action="append", type=int, default=[], help="extract a zero-based frame")
    parser.add_argument("--sync", action="append", nargs=2, type=int, default=[],
                        metavar=("FRAME", "WAV_SAMPLE"), help="measure a selected visual/audio marker pair")
    args = parser.parse_args()
    try:
        inspect(args.directory, args.frame, args.sync)
    except (OSError, ValueError, KeyError, struct.error) as error:
        parser.exit(1, f"Invalid capture: {error}\n")


if __name__ == "__main__":
    main()
