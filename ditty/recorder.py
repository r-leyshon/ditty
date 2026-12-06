"""Isolated microphone recorder, run as a short-lived child process.

    python -m ditty.recorder OUT.wav [RATE] [MAX_SECONDS]
    python -m ditty.recorder --devices

Why a separate process: CoreAudio/PortAudio calls can block forever in native code
(for example while macOS asks for microphone permission, or after the output device
changes). A thread stuck there can't be interrupted or killed, but a child process
can simply be killed by the parent, so the CLI never freezes.

Protocol: one JSON object per line on stdout. Recording stops when the parent writes
a line to stdin (or closes it) or sends SIGTERM/SIGINT. The WAV is written *before*
the stream is closed, so a hang while closing can't lose the audio.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
import wave


def _emit(event: str, **fields) -> None:
    print(json.dumps({"event": event, **fields}), flush=True)


def _device_name(sd, device) -> str:
    try:
        return str(sd.query_devices(device)["name"])
    except Exception:  # noqa: BLE001 - diagnostics only
        return "unknown"


def devices() -> int:
    try:
        import sounddevice as sd
    except Exception as exc:  # noqa: BLE001
        _emit("error", message=f"Audio input unavailable: {exc}")
        return 1
    info: dict = {"portaudio": str(sd.get_portaudio_version()[1])}
    try:
        default_in, default_out = sd.default.device
        info["input"] = _device_name(sd, default_in) if default_in is not None and default_in >= 0 else None
        info["output"] = _device_name(sd, default_out) if default_out is not None and default_out >= 0 else None
        info["input_count"] = sum(1 for d in sd.query_devices() if d["max_input_channels"] > 0)
    except Exception as exc:  # noqa: BLE001
        info["error"] = str(exc)
    _emit("devices", **info)
    return 0


def record(out_path: str, rate: int, max_seconds: int) -> int:
    t_begin = time.monotonic()
    try:
        import numpy as np
        import sounddevice as sd
    except Exception as exc:  # noqa: BLE001
        _emit("error", message=f"Audio input unavailable: {exc}")
        return 1

    stop = threading.Event()
    chunks: list = []
    stats = {"frames": 0, "callbacks": 0, "first_s": None, "flags": 0}
    max_frames = rate * max_seconds
    t_open = time.monotonic()

    def _callback(indata, _frames, _time_info, status) -> None:
        if stats["first_s"] is None:
            stats["first_s"] = round(time.monotonic() - t_open, 3)
        stats["callbacks"] += 1
        if status:
            stats["flags"] += 1
        if stats["frames"] < max_frames:
            chunks.append(indata.copy())
            stats["frames"] += len(indata)
            if stats["frames"] >= max_frames:
                stop.set()

    def _watch_stdin() -> None:
        try:
            sys.stdin.readline()
        finally:
            stop.set()

    threading.Thread(target=_watch_stdin, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    try:
        stream = sd.InputStream(samplerate=rate, channels=1, dtype="int16", callback=_callback)
        stream.start()
    except Exception as exc:  # noqa: BLE001
        _emit("error", message=f"Could not open the microphone: {exc}")
        os._exit(1)

    _emit(
        "ready",
        open_s=round(time.monotonic() - t_open, 3),
        startup_s=round(time.monotonic() - t_begin, 3),
        device=_device_name(sd, stream.device),
        samplerate=float(stream.samplerate),
    )

    stop.wait(max_seconds + 5)

    data = list(chunks)
    pcm = np.concatenate(data) if data else np.zeros(0, dtype="int16")
    with wave.open(out_path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm.tobytes())
    _emit(
        "done",
        path=out_path,
        frames=len(pcm),
        seconds=round(len(pcm) / rate, 2),
        peak=int(np.abs(pcm.astype("int32")).max()) if len(pcm) else 0,
        callbacks=stats["callbacks"],
        first_callback_s=stats["first_s"],
        status_flags=stats["flags"],
    )

    # Close last: the audio is already safe on disk if this blocks and we get killed.
    t_close = time.monotonic()
    try:
        stream.abort()
        stream.close()
    except Exception:  # noqa: BLE001
        pass
    _emit("closed", close_s=round(time.monotonic() - t_close, 3))
    # Skip interpreter shutdown: sounddevice's atexit hook can also block in PortAudio.
    os._exit(0)


def main(argv: list[str]) -> int:
    if argv[:1] == ["--devices"]:
        return devices()
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    rate = int(argv[1]) if len(argv) > 1 else 16_000
    max_seconds = int(argv[2]) if len(argv) > 2 else 60
    return record(argv[0], rate, max_seconds)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
