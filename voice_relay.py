#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["imageio-ffmpeg>=0.6"]
# ///
"""Voice relay: every voice memo from the iPhone goes to one T3 Code thread.

POST /voice with the audio file as the body and the header X-Relay-Secret.
The relay converts the audio with ffmpeg to 16 kHz mono float32 PCM, has T3's
own speech-to-text transcribe it and sends that text to the thread THREAD_ID.
A busy thread gets the text as its next turn. The relay never starts a thread.
It returns JSON:

    {"text": "...", "threadId": "...", "url": "t3code://threads/<env>/<thread>"}

The url opens the thread in the T3 iOS app. Configuration comes from .env
next to this script, or from the environment, which wins; .env.example and
README.md list every variable.

Usage:
    ./voice_relay.py           run the relay
    ./voice_relay.py install   install and start it as a systemd user service
"""

import hmac
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import imageio_ffmpeg

SCRIPT = Path(__file__).resolve()
SERVICE = Path.home() / ".config/systemd/user/voice-relay.service"


def load_env_file(path: Path) -> None:
    """KEY=VALUE lines from .env into the environment, without overriding a
    variable that is already set. Blank lines and # comments are skipped."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def required(name: str) -> str:
    """An environment variable that must be set and not empty: an empty
    RELAY_SECRET would let every request in."""
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Set {name} in {SCRIPT.parent / '.env'}; see .env.example.")
    return value


load_env_file(SCRIPT.parent / ".env")
T3_URL = os.environ.get("T3_URL", "http://localhost:3773")
T3_TOKEN = required("T3_TOKEN")
RELAY_SECRET = required("RELAY_SECRET")
THREAD_ID = required("THREAD_ID")
SPEECH_LANGUAGE = os.environ.get("SPEECH_LANGUAGE", "nl")
PORT = int(os.environ.get("PORT", "48765"))
T3_CLI = os.path.expanduser(os.environ.get("T3_CLI", "~/.local/bin/t3"))
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# T3 accepts at most five minutes of audio.
MAX_SECONDS = 300
# Seconds for ffmpeg, a T3 request or `t3 thread send`, so a hung call never
# holds a request.
TIMEOUT = 120


def to_pcm(audio: bytes) -> bytes:
    """Any audio format ffmpeg reads, such as m4a, as 16 kHz mono float32."""
    with tempfile.NamedTemporaryFile() as source:
        source.write(audio)
        source.flush()
        return subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-loglevel", "error",
                "-i", source.name, "-t", str(MAX_SECONDS),
                "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1",
            ],
            check=True, capture_output=True, timeout=TIMEOUT,
        ).stdout


def t3_request(path: str, body: bytes | None = None) -> dict:
    request = urllib.request.Request(
        T3_URL + path, data=body, headers={"Authorization": f"Bearer {T3_TOKEN}"}
    )
    if body is not None:
        request.add_header("Content-Type", "application/octet-stream")
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def transcribe(pcm: bytes) -> str:
    """The body format of encodeSpeechPcmRequest in T3's packages/shared/src/speech.ts:
    the options' JSON length as uint32 little-endian, the options, then the PCM."""
    options = json.dumps({
        "speechLanguage": SPEECH_LANGUAGE,
        "speechTranslateToEnglish": False,
        "speechCustomWords": [],
        "speechRemoveFillerWords": True,
        "speechSilenceFiltering": True,
    }).encode()
    body = struct.pack("<I", len(options)) + options + pcm
    return t3_request("/api/voice/transcribe", body)["text"].strip()


def send_to_thread(text: str) -> None:
    subprocess.run(
        [T3_CLI, "thread", "send", THREAD_ID, "-"],
        input=text, check=True, capture_output=True, text=True, timeout=TIMEOUT,
    )


def thread_url(environment_id: str, thread_id: str) -> str:
    """The deep link of the T3 mobile app. Source, T3 v0.1.12: scheme in
    apps/mobile/app.config.ts:99, route threads/:environmentId/:threadId in
    apps/mobile/src/Stack.tsx:445, encoding as in
    apps/mobile/src/features/agent-awareness/notificationPayload.ts:45."""
    return f"t3code://threads/{quote(environment_id, safe='')}/{quote(thread_id, safe='')}"


class Handler(BaseHTTPRequestHandler):
    # Seconds a client may stay silent, so a slow client never holds a thread.
    timeout = 30

    def reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self) -> bytes:
        """The request body, with a Content-Length or chunked, as the
        Shortcuts app on the iPhone sends a file."""
        if "chunked" not in self.headers.get("Transfer-Encoding", "").lower():
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(min(max(length, 0), MAX_UPLOAD_BYTES + 1))
        body = b""
        while size := int(self.rfile.readline().split(b";")[0], 16):
            if size < 0:
                raise ValueError("negative chunk size")
            body += self.rfile.read(min(size, MAX_UPLOAD_BYTES + 1 - len(body)))
            if len(body) > MAX_UPLOAD_BYTES:
                return body
            self.rfile.readline()
        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
            pass
        return body

    def do_POST(self) -> None:
        print(f"POST {self.path} from {self.client_address[0]}: {self.headers.get('Content-Type')}, "
              f"length {self.headers.get('Content-Length')}, {self.headers.get('Transfer-Encoding')}", flush=True)
        if self.path != "/voice":
            return self.reply(404, {"error": "not found"})
        secret = self.headers.get("X-Relay-Secret", "")
        if not hmac.compare_digest(secret.encode(), RELAY_SECRET.encode()):
            return self.reply(401, {"error": "wrong secret"})
        try:
            audio = self.read_body()
        except ValueError:
            audio = b""
        if not 0 < len(audio) <= MAX_UPLOAD_BYTES:
            return self.reply(400, {"error": f"send the audio file as the body, at most {MAX_UPLOAD_BYTES >> 20} MB"})
        try:
            pcm = to_pcm(audio)
        except subprocess.CalledProcessError as error:
            return self.reply(400, {"error": f"ffmpeg: {error.stderr.decode()[-500:]}"})
        except subprocess.TimeoutExpired:
            return self.reply(504, {"error": "ffmpeg timed out"})
        try:
            text = transcribe(pcm)
            if not text:
                return self.reply(422, {"error": "no speech recognized"})
            # Before the message goes out, so a failure here never leaves a
            # message the Shortcut does not hear about.
            environment_id = t3_request("/.well-known/t3/environment")["environmentId"]
            send_to_thread(text)
        except urllib.error.HTTPError as error:
            return self.reply(502, {"error": f"T3: {error.read().decode()[:500]}"})
        except subprocess.CalledProcessError as error:
            return self.reply(502, {"error": f"t3 thread send: {error.stderr[-500:]}"})
        except subprocess.TimeoutExpired:
            return self.reply(504, {"error": "t3 thread send timed out"})
        except (OSError, KeyError, ValueError) as error:
            return self.reply(502, {"error": f"T3: {error!r}"[:500]})
        self.reply(200, {"text": text, "threadId": THREAD_ID, "url": thread_url(environment_id, THREAD_ID)})


def install() -> None:
    """Writes the systemd user unit for this checkout and starts it. The
    settings are already checked: the required ones are read on import."""
    uv = shutil.which("uv")
    if not uv:
        sys.exit("uv not found on PATH; install it first: https://docs.astral.sh/uv/")
    SERVICE.parent.mkdir(parents=True, exist_ok=True)
    SERVICE.write_text(f"""[Unit]
Description=Voice relay: voice memos from the iPhone to one T3 Code thread
After=t3code.service

[Service]
ExecStart="{uv}" run --script "{SCRIPT}"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", SERVICE.name], check=True)
    # restart, not start, so a second install after `git pull` loads the new code.
    subprocess.run(["systemctl", "--user", "restart", SERVICE.name], check=True)
    print(f"Installed {SERVICE} and started it on port {PORT}.")


def main() -> None:
    if sys.argv[1:] == ["install"]:
        return install()
    if sys.argv[1:]:
        sys.exit(__doc__)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Voice relay on port {PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
