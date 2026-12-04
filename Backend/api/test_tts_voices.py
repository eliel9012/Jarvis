import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

import server


def events(stream):
    return [json.loads(line) for line in stream]


class FakeVibeVoice:
    sample_rate = 24_000

    def __init__(self):
        self.calls = []

    def generate(self, text, voice, **kwargs):
        self.calls.append((text, voice))
        yield SimpleNamespace(audio=np.full(2_400, 0.1, dtype=np.float32))


class TTSVoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.snapshot = Path(self.tmp.name)
        (self.snapshot / "voices").mkdir()
        (self.snapshot / "voices" / "pt-Spk0_woman.safetensors").write_bytes(b"x")
        self.cfg = {
            **server.TTS_CFG,
            "voices": ["pm_alex", "pf_dora"],
            "vibevoice": {
                "model": "mlx-community/VibeVoice-Realtime-0.5B-fp16",
                "voices": {"pt-Spk0_woman": "Feminina", "pt-Spk1_man": "Masculina"},
            },
        }

    def tearDown(self):
        self.tmp.cleanup()

    def patched(self):
        return (
            patch.dict(server.TTS_CFG, self.cfg, clear=True),
            patch("server.hf_snapshot", return_value=self.snapshot),
            patch("server.hf_cached", return_value=True),
        )

    def test_vibevoice_voice_available_only_when_cached(self):
        a, b, c = self.patched()
        with a, b, c:
            voices = {v["id"]: v for v in server.tts_voices()}
        self.assertTrue(voices["pm_alex"]["available"])
        self.assertTrue(voices["vibevoice:pt-Spk0_woman"]["available"])
        self.assertTrue(voices["vibevoice:pt-Spk0_woman"]["experimental"])
        self.assertFalse(voices["vibevoice:pt-Spk1_man"]["available"])

    def test_no_vibevoice_config_lists_only_kokoro(self):
        cfg = {k: v for k, v in self.cfg.items() if k != "vibevoice"}
        with patch.dict(server.TTS_CFG, cfg, clear=True):
            engines = {v["engine"] for v in server.tts_voices()}
        self.assertEqual(engines, {"kokoro"})

    def test_vibevoice_prefix_routes_to_vibevoice_by_sentence(self):
        fake = FakeVibeVoice()
        with patch.dict(server.TTS_CFG, self.cfg, clear=True), patch(
            "server.load_vibevoice", return_value=fake
        ):
            result = events(
                server.stream_tts_audio(
                    "Bom dia. Hoje faz sol.", server.TTS_CFG["model"], voice="vibevoice:pt-Spk0_woman"
                )
            )
        self.assertEqual(result[0], {"type": "ready", "sample_rate": 24_000})
        self.assertEqual([e["type"] for e in result[1:]], ["audio", "audio", "done"])
        self.assertEqual(fake.calls, [("Bom dia.", "pt-Spk0_woman"), ("Hoje faz sol.", "pt-Spk0_woman")])

    def test_long_text_is_split_for_vibevoice(self):
        fake = FakeVibeVoice()
        text = "Primeira frase bem longa sobre o tempo em Franca hoje. " * 4
        with patch.dict(server.TTS_CFG, self.cfg, clear=True), patch(
            "server.load_vibevoice", return_value=fake
        ):
            events(server.stream_vibevoice_audio(text, "pt-Spk0_woman"))
        self.assertGreater(len(fake.calls), 1)
        self.assertTrue(all(len(t) <= 120 for t, _ in fake.calls))

    def test_kokoro_uses_requested_voice(self):
        model = SimpleNamespace(calls=[])

        def generate(chunk, voice, **kwargs):
            model.calls.append(voice)
            return SimpleNamespace(audio=np.zeros(240, dtype=np.float32) + 0.1)

        model.generate = generate
        with patch("server.load_tts", return_value=model):
            events(server.stream_kokoro_audio("Olá.", "mlx-community/Kokoro-82M-bf16", voice="pf_dora"))
        self.assertEqual(model.calls, ["pf_dora"])

    def test_missing_vibevoice_model_yields_error_event(self):
        with patch.dict(server.TTS_CFG, self.cfg, clear=True), patch(
            "server.hf_snapshot", return_value=None
        ), patch("server._vibevoice_model", None):
            result = events(server.stream_vibevoice_audio("Olá.", "pt-Spk0_woman"))
        self.assertEqual(result[-1]["type"], "error")
        self.assertIn("cache", result[-1]["detail"])

    def test_stream_endpoint_rejects_unknown_and_uncached_voices(self):
        client = TestClient(server.app)
        a, b, c = self.patched()
        with a, b, c:
            unknown = client.post("/tts/stream", json={"text": "Oi.", "voice": "nada"})
            uncached = client.post("/tts/stream", json={"text": "Oi.", "voice": "vibevoice:pt-Spk1_man"})
            listed = client.get("/tts/voices").json()
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(uncached.status_code, 409)
        self.assertEqual(listed["default"], "pm_alex")
        self.assertIn("vibevoice:pt-Spk0_woman", [v["id"] for v in listed["voices"]])


if __name__ == "__main__":
    unittest.main()
