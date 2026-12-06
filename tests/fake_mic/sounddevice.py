"""Stand-in for the real `sounddevice`, injected into the recorder child via PYTHONPATH.

Behaviour is chosen with the FAKE_MIC_MODE environment variable:
ok | silent | no_callback | hang_start | hang_close | error_start
"""

import os
import threading
import time
import types

import numpy as np

MODE = os.environ.get("FAKE_MIC_MODE", "ok")

default = types.SimpleNamespace(device=(0, 1))


def get_portaudio_version():
    return (1900, "Fake PortAudio")


def query_devices(device=None, kind=None):
    devices = [
        {"name": "Fake Mic", "max_input_channels": 1},
        {"name": "Fake Speakers", "max_input_channels": 0},
    ]
    if device is None:
        return devices
    return devices[device]


class InputStream:
    def __init__(self, *, callback, samplerate=16000, **_kwargs) -> None:
        self.callback = callback
        self.samplerate = samplerate
        self.device = 0
        self._running = False

    def start(self) -> None:
        if MODE == "error_start":
            raise RuntimeError("Error opening InputStream: Internal PortAudio error")
        if MODE == "hang_start":
            threading.Event().wait()  # never returns, like a wedged CoreAudio call
        self._running = True
        if MODE == "no_callback":
            return
        threading.Thread(target=self._feed, daemon=True).start()

    def _feed(self) -> None:
        while self._running:
            block = np.zeros((1600, 1), dtype="int16")
            if MODE != "silent":
                block[:] = 1000
            self.callback(block, len(block), None, None)
            time.sleep(0.1)

    def abort(self) -> None:
        if MODE == "hang_close":
            threading.Event().wait()
        self._running = False

    def close(self) -> None:
        self._running = False
