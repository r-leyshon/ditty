"""Functional tests for voice mode. Run: uv run python -m unittest discover -s tests -v"""

from __future__ import annotations

import io
import os
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

from ditty import settings as settings_mod
from ditty import voice

RATE = 16_000
FAKE_MIC_DIR = str(Path(__file__).parent / "fake_mic")


def fake_mic(mode: str):
    """Make the recorder child import the fake `sounddevice` in the given mode."""
    return mock.patch.dict(os.environ, {"PYTHONPATH": FAKE_MIC_DIR, "FAKE_MIC_MODE": mode})


def hold(seconds: float):
    return lambda: time.sleep(seconds)


class RecordUtteranceTests(unittest.TestCase):
    def test_records_valid_wav(self) -> None:
        with fake_mic("ok"):
            wav = voice.record_utterance(hold(0.8))
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual(w.getframerate(), RATE)
            self.assertEqual(w.getnchannels(), 1)
            self.assertGreater(w.getnframes(), RATE * 0.5)

    def test_back_to_back_recordings_both_work(self) -> None:
        # Regression: the second recording in a session is the one that stalled.
        with fake_mic("ok"):
            first = voice.record_utterance(hold(0.6))
            started = time.monotonic()
            second = voice.record_utterance(hold(0.6))
        self.assertTrue(first and second)
        self.assertLess(time.monotonic() - started, 6)

    def test_on_ready_fires_before_waiting_for_stop(self) -> None:
        order: list[str] = []
        with fake_mic("ok"):
            voice.record_utterance(
                lambda: (order.append("stop"), time.sleep(0.6)),
                on_ready=lambda: order.append("ready"),
            )
        self.assertEqual(order, ["ready", "stop"])

    def test_stuck_close_keeps_audio_and_kills_recorder(self) -> None:
        log: list[str] = []
        with fake_mic("hang_close"), mock.patch.object(voice, "MIC_REAP_TIMEOUT_S", 0.5):
            started = time.monotonic()
            wav = voice.record_utterance(hold(0.8), debug=log.append)
            elapsed = time.monotonic() - started
        self.assertTrue(wav, "audio is saved before the stream is closed")
        self.assertLess(elapsed, 5, "a stuck close must not freeze the prompt")
        self.assertTrue(any("killed" in line for line in log), log)

    def test_stuck_start_times_out_instead_of_freezing(self) -> None:
        log: list[str] = []
        with fake_mic("hang_start"), mock.patch.object(
            voice, "MIC_START_TIMEOUT_S", 2.0
        ), mock.patch.object(voice, "MIC_REAP_TIMEOUT_S", 0.5):
            started = time.monotonic()
            with self.assertRaises(voice.VoiceError) as ctx:
                voice.record_utterance(hold(5), debug=log.append)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 6)
        self.assertIn("didn't start", str(ctx.exception))
        self.assertTrue(any("killed" in line for line in log), log)

    def test_open_error_is_reported(self) -> None:
        with fake_mic("error_start"), self.assertRaises(voice.VoiceError) as ctx:
            voice.record_utterance(hold(0.4))
        self.assertIn("Could not open the microphone", str(ctx.exception))

    def test_no_audio_reports_mic_permission(self) -> None:
        with fake_mic("no_callback"), self.assertRaises(voice.VoiceError) as ctx:
            voice.record_utterance(hold(0.6))
        self.assertIn("Microphone", str(ctx.exception))

    def test_silence_reports_mic_permission(self) -> None:
        with fake_mic("silent"), self.assertRaises(voice.VoiceError) as ctx:
            voice.record_utterance(hold(0.8))
        self.assertIn("silence", str(ctx.exception))

    def test_too_short_is_rejected(self) -> None:
        with fake_mic("ok"), self.assertRaises(voice.VoiceError) as ctx:
            voice.record_utterance(hold(0.01))
        self.assertIn("too short", str(ctx.exception).lower())

    def test_ctrl_c_propagates_and_never_hangs(self) -> None:
        def interrupt() -> None:
            raise KeyboardInterrupt

        with fake_mic("hang_close"), mock.patch.object(voice, "MIC_REAP_TIMEOUT_S", 0.5):
            started = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                voice.record_utterance(interrupt)
        self.assertLess(time.monotonic() - started, 5)

    def test_temp_files_are_cleaned_up(self) -> None:
        tmp = Path(tempfile.gettempdir())
        before = set(tmp.glob("ditty-mic-*.wav"))
        with fake_mic("ok"):
            voice.record_utterance(hold(0.6))
        self.assertEqual(set(tmp.glob("ditty-mic-*.wav")), before)

    def test_telemetry_is_emitted(self) -> None:
        log: list[str] = []
        with fake_mic("ok"):
            voice.record_utterance(hold(0.6), debug=log.append)
        text = "\n".join(log)
        for expected in ("spawned recorder", "'ready'", "device", "stop requested", "'done'", "exited"):
            self.assertIn(expected, text)

    def test_mic_diagnostics_reports_devices(self) -> None:
        with fake_mic("ok"):
            info = voice.mic_diagnostics()
        self.assertEqual(info["input"], "Fake Mic")
        self.assertEqual(info["output"], "Fake Speakers")


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"DITTY_CONFIG_DIR": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_defaults_when_missing(self) -> None:
        s = settings_mod.Settings.load()
        self.assertEqual(s.voice_name, "Kore")
        self.assertEqual(s.voice_style, "")

    def test_roundtrip(self) -> None:
        settings_mod.Settings(voice_name="Puck", voice_style="warm and playful").save()
        s = settings_mod.Settings.load()
        self.assertEqual((s.voice_name, s.voice_style), ("Puck", "warm and playful"))
        self.assertEqual(settings_mod.settings_path().parent, Path(self.tmp.name))

    def test_voice_mode_is_never_stored(self) -> None:
        # Voice costs money, so it is opt-in per run; only the voice itself persists.
        settings_mod.Settings(voice_name="Puck").save()
        self.assertNotIn("voice_mode", settings_mod.settings_path().read_text(encoding="utf-8"))

    def test_corrupt_file_falls_back_to_defaults(self) -> None:
        settings_mod.settings_path().write_text("{not json", encoding="utf-8")
        self.assertEqual(settings_mod.Settings.load().voice_name, "Kore")

    def test_blank_voice_falls_back_to_default(self) -> None:
        settings_mod.Settings(voice_name="  ").save()
        self.assertEqual(settings_mod.Settings.load().voice_name, "Kore")


class TextHelperTests(unittest.TestCase):
    def test_spoken_commands(self) -> None:
        self.assertEqual(voice.spoken_command("Preview."), "/preview")
        self.assertEqual(voice.spoken_command("ok ditty, change voice"), "/change-voice")
        self.assertIsNone(voice.spoken_command("make the chorus brighter"))

    def test_speakable_strips_fences_and_truncates(self) -> None:
        text = "**Nice!** [Chorus]\n```json\n{}\n```\n" + "Another sentence. " * 100
        out = voice.speakable(text)
        self.assertNotIn("```", out)
        self.assertNotIn("[Chorus]", out)
        self.assertTrue(out.endswith("The rest is on screen."))


if __name__ == "__main__":
    unittest.main()
