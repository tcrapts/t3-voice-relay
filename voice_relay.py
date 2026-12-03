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

The url opens the thread in the T3 iOS app. On a failure it returns
{"error": "...", "url": "..."}, so the Shortcut can still open the app. Configuration comes from .env
next to this script, or from the environment, which wins; .env.example and
README.md list every variable.

Usage:
    ./voice_relay.py           run the relay
    ./voice_relay.py install   install and start it as a systemd user service
"""

import array
import hmac
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import traceback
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
# Opens the T3 iOS app when the thread url is unknown.
APP_URL = "t3code://"


def to_pcm(audio: bytes) -> bytes:
    """Any audio format ffmpeg reads, such as m4a, as 16 kHz mono float32.

    ffmpeg writes 16-bit samples, not float32: its resampler overshoots 1.0 on
    a loud recording, and T3 rejects every float sample outside [-1, 1] with
    "audio contains an invalid PCM sample". 16-bit output saturates instead."""
    with tempfile.NamedTemporaryFile() as source:
        source.write(audio)
        source.flush()
        return s16le_to_f32le(subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-loglevel", "error",
                "-i", source.name, "-t", str(MAX_SECONDS),
                "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
            ],
            check=True, capture_output=True, timeout=TIMEOUT,
        ).stdout)


def s16le_to_f32le(raw: bytes) -> bytes:
    """16-bit little-endian samples as float32 little-endian in [-1, 1)."""
    samples = array.array("h", raw[: len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    floats = array.array("f", (sample / 32768.0 for sample in samples))
    if sys.byteorder == "big":
        floats.byteswap()
    return floats.tobytes()


def mask(text: str) -> str:
    """Text for the log or a reply, without the T3 token or the relay secret."""
    for secret in (T3_TOKEN, RELAY_SECRET):
        text = text.replace(secret, "***")
    return text


def t3_error(error: urllib.error.HTTPError) -> str:
    """T3's status and error message, such as
    "400 SpeechInvalidAudioError: audio contains an invalid PCM sample"."""
    with error:
        body = error.read().decode(errors="replace")
    try:
        detail = json.loads(body)
        if isinstance(detail, dict):
            body = ": ".join(str(detail[key]) for key in ("_tag", "message", "error") if detail.get(key)) or body
    except ValueError:
        pass
    return f"{error.code} {body}"[:500]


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


def environment_thread_url() -> str:
    return thread_url(t3_request("/.well-known/t3/environment")["environmentId"], THREAD_ID)


def fallback_url() -> str:
    """The url of the thread for a failure; the T3 app itself when T3 does
    not tell its environment."""
    try:
        return environment_thread_url()
    except Exception:  # noqa: BLE001  any failure falls back to the app
        return APP_URL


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

    def fail(self, status: int, error: str, detail: str = "", url: str | None = None) -> None:
        """A failure: the reason in the journal and JSON with `error` and a
        `url`, so the Shortcut always has something to open. Without the
        secret the url is the app's, so the reply reveals no thread."""
        print(mask(f"Failed with {status}: {error}" + (f" ({detail})" if detail else "")), flush=True)
        self.reply(status, {"error": mask(error), "url": url or fallback_url()})

    def do_POST(self) -> None:
        print(f"POST {self.path} from {self.client_address[0]}: {self.headers.get('Content-Type')}, "
              f"length {self.headers.get('Content-Length')}, {self.headers.get('Transfer-Encoding')}", flush=True)
        if self.path != "/voice":
            return self.fail(404, "not found", url=APP_URL)
        secret = self.headers.get("X-Relay-Secret", "")
        if not hmac.compare_digest(secret.encode(), RELAY_SECRET.encode()):
            return self.fail(401, "wrong secret", url=APP_URL)
        try:
            self.relay()
        except Exception as error:  # noqa: BLE001  the Shortcut still gets a url
            self.fail(500, f"relay error: {error!r}"[:500], traceback.format_exc())

    def relay(self) -> None:
        try:
            audio = self.read_body()
        except ValueError:
            audio = b""
        if not 0 < len(audio) <= MAX_UPLOAD_BYTES:
            return self.fail(400, f"send the audio file as the body, at most {MAX_UPLOAD_BYTES >> 20} MB")
        try:
            pcm = to_pcm(audio)
        except subprocess.CalledProcessError as error:
            return self.fail(400, f"ffmpeg: {error.stderr.decode(errors='replace')[-500:]}")
        except subprocess.TimeoutExpired:
            return self.fail(504, "ffmpeg timed out")
        try:
            text = transcribe(pcm)
        except urllib.error.HTTPError as error:
            return self.fail(502, f"T3 transcription failed: {t3_error(error)}")
        except (OSError, KeyError, ValueError) as error:
            return self.fail(502, f"T3 transcription failed: {error!r}"[:500])
        if not text:
            return self.fail(422, "no speech recognized")
        try:
            # Before the message goes out, so a failure here never leaves a
            # message the Shortcut does not hear about.
            url = environment_thread_url()
        except urllib.error.HTTPError as error:
            return self.fail(502, f"T3 environment: {t3_error(error)}", url=APP_URL)
        except (OSError, KeyError, ValueError) as error:
            return self.fail(502, f"T3 environment: {error!r}"[:500], url=APP_URL)
        try:
            send_to_thread(text)
        except subprocess.CalledProcessError as error:
            return self.fail(502, f"t3 thread send: {error.stderr[-500:]}", url=url)
        except subprocess.TimeoutExpired:
            return self.fail(504, "t3 thread send timed out", url=url)
        self.reply(200, {"text": text, "threadId": THREAD_ID, "url": url})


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
