"""Exercise the V02 handoff with two real frames from a V01 capture."""

from array import array
from bisect import bisect_right
import csv
import hashlib
import json
import mmap
import multiprocessing as mp
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
import platform
import statistics
import struct
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from uuid import uuid4


VERSION = 1
POSITION_US = (6_000_000, 8_000_000)
HEADER_BYTES = 8
CAPACITY = 4 * 1024 * 1024
TIMEOUT = 20


def send(connection, message):
    connection.send_bytes(json.dumps(message).encode("utf-8"))


def receive(connection):
    if not connection.poll(TIMEOUT):
        raise TimeoutError("Timed out waiting for a control message")
    return json.loads(connection.recv_bytes())


def source_frames(source):
    with (source / "frames.csv").open(newline="") as index:
        rows = [{key: int(value) for key, value in row.items()}
                for row in csv.DictReader(index)]
    timestamps = [row["pts_us"] for row in rows]
    indices = [bisect_right(timestamps, position) - 1 for position in POSITION_US]
    if min(indices) < 0 or indices[0] == indices[1]:
        raise ValueError("Expected distinct source frames at both probe positions")
    return [rows[index] for index in indices]


def read_frame(stream, frame):
    stream.seek(frame["offset_bytes"])
    size = frame["width"] * frame["height"] * 4
    pixels = stream.read(size)
    if len(pixels) != size:
        raise ValueError("Incomplete BGRA frame")
    return pixels


def stage_capture(source, directory):
    frames = []
    with (source / "video.bgra").open("rb") as original:
        with (directory / "video.bgra").open("wb") as staged:
            for frame in source_frames(source):
                frames.append(dict(frame, offset_bytes=staged.tell()))
                staged.write(read_frame(original, frame))
            staged.flush()
            os.fsync(staged.fileno())
    with (directory / "session.pending.json").open("w", encoding="utf-8") as manifest:
        json.dump({"schemaVersion": 1, "video": "video.bgra", "frames": frames}, manifest)
        manifest.flush()
        os.fsync(manifest.fileno())


def half_size(pixels, width, height):
    output = bytearray()
    stride = width * 4
    for row in range(0, height, 2):
        start = row * stride
        words = array("I")
        words.frombytes(pixels[start:start + stride])
        output.extend(words[::2].tobytes())
    return output


def publish_preview(directory, position, mapping, lock, request_id):
    manifest = json.loads((directory / "session.json").read_text(encoding="utf-8"))
    frames = manifest["frames"]
    index = bisect_right([frame["pts_us"] for frame in frames], position) - 1
    if index < 0:
        return {"error": "position_before_excerpt"}
    frame = frames[index]
    with (directory / manifest["video"]).open("rb") as stream:
        pixels = read_frame(stream, frame)
    width, height = frame["width"], frame["height"]
    preview = half_size(pixels, width, height)
    if len(preview) + HEADER_BYTES > CAPACITY:
        return {"error": "preview_exceeds_capacity"}
    with lock:
        start = perf_counter_ns()
        mapping[HEADER_BYTES:HEADER_BYTES + len(preview)] = preview
        copy_ns = perf_counter_ns() - start
        struct.pack_into("<Q", mapping, 0, request_id)
    return {
        "ptsUs": frame["pts_us"],
        "sourceSize": [width, height],
        "previewSize": [(width + 1) // 2, (height + 1) // 2],
        "bytes": len(preview),
        "writeNs": copy_ns,
    }


def worker(address, tag, session, source, directory, lock, listening):
    state = "idle"
    authkey = bytes(mp.current_process().authkey)
    with Listener(address, family="AF_PIPE", authkey=authkey) as listener:
        listening.set()
        with listener.accept() as connection, mmap.mmap(-1, CAPACITY, tagname=tag) as mapping:
            while True:
                request = receive(connection)
                request_id = request["requestId"]
                envelope = {"version": VERSION, "sessionId": session, "requestId": request_id}
                operation = request["op"]
                result = {}
                if request["version"] != VERSION or request["sessionId"] != session:
                    result["error"] = "protocol_or_session_mismatch"
                elif operation == "close":
                    return
                elif operation == "start" and state == "idle":
                    state = "preparing"
                    stage_capture(source, directory)
                    state = "recording"
                elif operation == "stop" and state == "recording":
                    state = "finalizing"
                    send(connection, dict(envelope, state=state, canOpenEditor=False))
                    try:
                        os.replace(directory / "session.pending.json", directory / "session.json")
                        state = "ready"
                    except OSError as error:
                        state = "failed"
                        result = {"error": error.strerror, "winerror": error.winerror,
                                  "recoverable": str(directory)}
                    event = "sealed" if state == "ready" else "sealFailed"
                    send(connection, dict(envelope, event=event, state=state,
                                          canOpenEditor=state == "ready", **result))
                    continue
                elif operation == "previewAt":
                    if state == "ready":
                        result = publish_preview(directory, request["positionUs"], mapping,
                                                 lock, request_id)
                    else:
                        result["error"] = "not_ready"
                elif operation not in ("status", "stop"):
                    result["error"] = "invalid_operation_or_state"
                send(connection, dict(envelope, state=state, canOpenEditor=state == "ready",
                                      **result))


def read_preview(mapping, lock, reply, latest_request):
    if reply["requestId"] != latest_request:
        return None
    with lock:
        if struct.unpack_from("<Q", mapping)[0] != latest_request:
            return None
        start = perf_counter_ns()
        pixels = mapping[HEADER_BYTES:HEADER_BYTES + reply["bytes"]]
        return pixels, perf_counter_ns() - start


def verify_frame(source_stream, frame, pixels, reply):
    width, height = frame["width"], frame["height"]
    expected = read_frame(source_stream, frame)
    assert reply["ptsUs"] == frame["pts_us"]
    assert reply["sourceSize"] == [width, height]
    assert reply["previewSize"] == [(width + 1) // 2, (height + 1) // 2]
    output = memoryview(pixels).cast("I")
    reference = memoryview(expected).cast("I")
    offset = 0
    for row in range(0, height, 2):
        for column in range(0, width, 2):
            assert output[offset] == reference[row * width + column]
            offset += 1
    assert offset == len(output)


def exercise(source, directory, fail_seal=False):
    directory.mkdir()
    # A destination directory makes the real atomic replacement fail.
    if fail_seal:
        (directory / "session.json").mkdir()
    session = uuid4().hex
    address = rf"\\.\pipe\ZoopRec-V02-{session}"
    tag = f"Local\\ZoopRec-V02-{session}"
    lock, listening = mp.Lock(), mp.Event()
    process = mp.Process(target=worker,
                         args=(address, tag, session, source, directory, lock, listening))
    with mmap.mmap(-1, CAPACITY, tagname=tag) as mapping:
        process.start()
        try:
            if not listening.wait(TIMEOUT):
                raise TimeoutError("Worker did not open its control pipe")
            with Client(address, family="AF_PIPE",
                        authkey=bytes(mp.current_process().authkey)) as connection:
                result = exercise_session(connection, source, directory, mapping, lock,
                                          session, fail_seal)
            process.join(TIMEOUT)
            if process.exitcode != 0:
                raise RuntimeError(f"Worker exited with code {process.exitcode}")
            return result
        finally:
            if process.is_alive():
                process.terminate()
                process.join()


def exercise_session(connection, source, directory, mapping, lock, session, fail_seal):
    serial = 0

    def request(operation, **parameters):
        nonlocal serial
        serial += 1
        send(connection, {"version": VERSION, "sessionId": session, "requestId": serial,
                          "op": operation, **parameters})
        return serial

    def response(request_id):
        reply = receive(connection)
        assert (reply["version"], reply["sessionId"], reply["requestId"]) == (
            VERSION, session, request_id)
        return reply

    idle = response(request("status"))
    started = response(request("start"))
    assert idle["state"] == "idle" and started["state"] == "recording"
    before = response(request("previewAt", positionUs=POSITION_US[0]))
    assert before["error"] == "not_ready" and not before["canOpenEditor"]
    stop = request("stop")
    finalizing = response(stop)
    assert finalizing["state"] == "finalizing" and not finalizing["canOpenEditor"]
    sealed = response(stop)
    repeated = response(request("stop"))
    transitions = [idle, started, finalizing, sealed, repeated]
    outcome = {
        "states": [reply["state"] for reply in transitions],
        "canOpenEditor": [reply["canOpenEditor"] for reply in transitions],
        "event": sealed["event"],
    }
    assert outcome["canOpenEditor"] == [False, False, False, not fail_seal, not fail_seal]
    if fail_seal:
        assert sealed["event"] == "sealFailed" and sealed["state"] == "failed"
        assert not sealed["canOpenEditor"] and not repeated["canOpenEditor"]
        assert repeated["state"] == "failed"
        pending = Path(sealed["recoverable"]) / "session.pending.json"
        recovery = json.loads(pending.read_text(encoding="utf-8"))
        with (pending.parent / recovery["video"]).open("rb") as staged:
            for frame in recovery["frames"]:
                read_frame(staged, frame)
        reply = response(request("previewAt", positionUs=POSITION_US[0]))
        assert reply["error"] == "not_ready"
        request("close")
        return dict(outcome, recoverableFrames=len(recovery["frames"]),
                    winerror=sealed["winerror"], error=sealed["error"])

    assert sealed["event"] == "sealed" and sealed["state"] == "ready"
    assert sealed["canOpenEditor"] and repeated["state"] == "ready"
    assert (directory / "session.json").is_file()
    assert not (directory / "session.pending.json").exists()

    observations = []
    with (source / "video.bgra").open("rb") as original:
        for position, frame in zip(POSITION_US, source_frames(source)):
            writer_times, reader_times = [], []
            for _ in range(12):
                request_id = request("previewAt", positionUs=position)
                reply = response(request_id)
                pixels, read_ns = read_preview(mapping, lock, reply, request_id)
                writer_times.append(reply["writeNs"])
                reader_times.append(read_ns)
            verify_frame(original, frame, pixels, reply)
            observations.append({
                "positionUs": position, "ptsUs": reply["ptsUs"],
                "sourceSize": reply["sourceSize"], "previewSize": reply["previewSize"],
                "pixelBytesPerDirection": reply["bytes"],
                "sha256": hashlib.sha256(pixels).hexdigest(),
                "iterations": len(writer_times),
                "writeMedianUs": statistics.median(writer_times) / 1000,
                "writeMaxUs": max(writer_times) / 1000,
                "readMedianUs": statistics.median(reader_times) / 1000,
                "readMaxUs": max(reader_times) / 1000,
            })
    # Delay pixel consumption until each queued control request has returned.
    queued = [request("previewAt", positionUs=position) for position in POSITION_US * 4]
    replies = [response(request_id) for request_id in queued]
    latest = queued[-1]
    assert all(read_preview(mapping, lock, reply, latest) is None for reply in replies[:-1])
    assert read_preview(mapping, lock, replies[0], queued[0]) is None
    pixels, _ = read_preview(mapping, lock, replies[-1], latest)
    assert hashlib.sha256(pixels).hexdigest() == observations[-1]["sha256"]
    request("close")
    return dict(outcome, preview=observations, supersededReplies=len(queued) - 1)


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python tools/v02/probe.py <V01 sample directory>")
    if not __debug__:
        raise SystemExit("Run without Python optimization so the probe assertions execute")
    source = Path(sys.argv[1]).resolve()
    with TemporaryDirectory(prefix="zooprec-v02-") as scratch:
        result = {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "sample": sys.argv[1],
            "bufferBytes": CAPACITY,
            "slotCount": 1,
            "success": exercise(source, Path(scratch) / "success"),
            "sealFailure": exercise(source, Path(scratch) / "failure", fail_seal=True),
        }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
