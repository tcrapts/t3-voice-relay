#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["imageio-ffmpeg>=0.6"]
# ///
"""Tests of voice_relay.py: ./test_voice_relay.py

They use the real ffmpeg and a fake T3 server, never your .env or T3."""

import array
import io
import json
import math
import os
import threading
import unittest
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeT3(BaseHTTPRequestHandler):
    """T3 rejecting the audio as it did on 3 December, with a known environment."""

    def do_GET(self) -> None:
        self.answer(200, {"environmentId": "env-1"})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.answer(400, {"_tag": "SpeechInvalidAudioError", "message": "audio contains an invalid PCM sample"})

    def answer(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


def serve(handler) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("localhost", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


fake_t3 = serve(FakeT3)
os.environ.update({
    "T3_URL": f"http://localhost:{fake_t3.server_port}",
    "T3_TOKEN": "test-token",
    "RELAY_SECRET": "test-secret",
    "THREAD_ID": "thread-1",
})
import voice_relay  # after the settings above


def square_wave_wav(seconds: float = 1.0, rate: int = 44100, frequency: int = 1000) -> bytes:
    """A full-scale square wave: resampling it to 16 kHz rings above full scale."""
    period = rate // frequency
    samples = array.array("h", (32767 if i % period < period // 2 else -32768 for i in range(int(seconds * rate))))
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples.tobytes())
    return out.getvalue()


class AudioTest(unittest.TestCase):
    def test_clipping_signal_stays_within_full_scale(self) -> None:
        samples = array.array("f", voice_relay.to_pcm(square_wave_wav()))
        self.assertGreater(len(samples), 15000)
        self.assertTrue(all(math.isfinite(s) and -1.0 <= s <= 1.0 for s in samples))
        # Still the loud signal, not silence or a scaled-down copy.
        self.assertGreater(max(samples), 0.99)


class ErrorReplyTest(unittest.TestCase):
    def test_t3_error_reply_has_error_and_thread_url(self) -> None:
        relay = serve(voice_relay.Handler)
        self.addCleanup(relay.shutdown)
        request = urllib.request.Request(
            f"http://localhost:{relay.server_port}/voice",
            data=square_wave_wav(), headers={"X-Relay-Secret": "test-secret"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=60)
        with caught.exception:
            reply = json.load(caught.exception)
        self.assertEqual(caught.exception.code, 502)
        self.assertIn("invalid PCM sample", reply["error"])
        self.assertEqual(reply["url"], "t3code://threads/env-1/thread-1")


if __name__ == "__main__":
    unittest.main()
