# t3-voice-relay

Press the Action Button on your iPhone, or tap an icon on your Home Screen,
speak, and your message lands in a [T3 Code](https://t3.codes) thread on your
own server.

## The idea

T3 Code runs on a server, with an agent thread that works for you. This relay
runs next to it and offers one small API: post a voice memo, and the relay
sends its text to that thread. An iOS Shortcut, on the Action Button or as an
app icon, records the memo, posts it and opens the thread in the T3 app. Every
memo goes to the same thread, so you talk to one assistant that keeps its
context.

## How it works

1. The Shortcut records audio and posts the file to `http://<server>:48765/voice`,
   with a shared secret in the header `X-Relay-Secret`.
2. The relay converts the audio with ffmpeg and has T3 transcribe it.
3. The relay sends the text to the thread with `t3 thread send`. If the agent is
   still busy, the message waits as its next turn; nothing is interrupted.
4. The relay answers with JSON: `text`, `threadId` and `url`, a
   `t3code://threads/<environmentId>/<threadId>` link that opens the thread in
   the T3 app. On a failure it answers with `error`, the reason, and still a
   `url`: the thread's, or `t3code://` to open the T3 app. The journal logs the
   reason, with T3's status and message.

A memo can be at most five minutes long; the relay cuts off the rest. The relay
never starts a thread of its own.

## Setup

You need a Linux server with systemd, a running T3 Code server and
[uv](https://docs.astral.sh/uv/). Run the relay as the same user as T3, because
`t3 thread send` signs in with that user's T3 data. The relay installs ffmpeg
itself.

Run every command below from the folder you clone into.

### 1. Get the code

```bash
git clone https://github.com/tcrapts/t3-voice-relay
cd t3-voice-relay
```

### 2. Configure

```bash
cp .env.example .env
chmod 600 .env
```

Fill in `.env`:

- `T3_TOKEN`: a T3 token for the transcription, with only the scope
  `orchestration:operate`. Make one with
  `t3 auth session issue --scope orchestration:operate --ttl 3650d --label voice-relay --token-only`.
- `RELAY_SECRET`: the secret the Shortcut sends. Make one with
  `openssl rand -hex 32`.
- `THREAD_ID`: the thread that gets your memos. `t3 thread list --project <path>`
  shows the ids of a project's threads.

### 3. Install and start

```bash
./voice_relay.py install
loginctl enable-linger "$USER"   # keep it running when you are logged out
```

`install` checks `.env`, writes the systemd user service `voice-relay.service`
for this folder and starts it. Check that it answers:
`curl -X POST http://<server>:48765/voice` returns `{"error": "wrong secret"}`.

To try the relay without installing it, run `./voice_relay.py`.

### 4. Make the Shortcut

Create a Shortcut, for example "Talk to T3", with these actions:

1. **Record Audio.** Set *Start Recording* to *Immediately* and *Finish
   Recording* to *On Tap*.
2. **Get Contents of URL**, with the URL `http://<server>:48765/voice`. Set
   *Method* to *POST*, add the header `X-Relay-Secret` with your secret, set
   *Request Body* to *File* and choose *Recorded Audio*. The action also
   passes on the JSON of an error status.
3. **Get Dictionary Value**: the value for the key `error` in *Contents of
   URL*.
4. **If** *Dictionary Value* *has any value*: **Show Notification** with the
   *Dictionary Value*. End the If.
5. **Get Dictionary Value**: the value for the key `url` in *Contents of URL*.
6. **If** *Dictionary Value* *has any value*: **Open URLs** with the
   *Dictionary Value*. *Otherwise*: **Show Notification** with *Contents of
   URL*, the raw reply, for example when the relay is unreachable. End the If.

Then start it in one of two ways:

- **Action Button:** *Settings* > *Action Button* > *Shortcut*, and choose it.
- **App icon:** in the Shortcuts app, touch and hold the Shortcut, choose
  *Share* > *Add to Home Screen*. Tap the icon to talk to T3. This works on
  every iPhone, including models without an Action Button.

On an error you see the reason as a notification, and the Shortcut still
opens the thread or the T3 app.

## Options

All settings live in `.env`; [.env.example](.env.example) lists them. A
variable in the environment wins over `.env`. Restart the relay after a change:
`systemctl --user restart voice-relay.service`.

| Variable          | Default                 | Meaning                                         |
| ----------------- | ----------------------- | ----------------------------------------------- |
| `T3_TOKEN`        | required                | T3 token with the scope `orchestration:operate` |
| `RELAY_SECRET`    | required                | Secret in the header `X-Relay-Secret`           |
| `THREAD_ID`       | required                | Thread that gets every memo                     |
| `SPEECH_LANGUAGE` | `nl`                    | Language of your memos, such as `en` or `de`    |
| `PORT`            | `48765`                 | Port the relay listens on                       |
| `T3_URL`          | `http://localhost:3773` | Address of the T3 server                        |
| `T3_CLI`          | `~/.local/bin/t3`       | Path of the `t3` command                        |

The speech model is the one you choose in T3's voice settings.

## Security

- Whoever has the secret gives orders to your agent: `t3 thread send` runs with
  the full access of the T3 server. Keep the secret private. If it leaks, put a
  new one in `.env`, restart the relay and update the header in the Shortcut.
- The relay speaks plain HTTP. Reach it only over a network you trust, such as
  your home network or [Tailscale](https://tailscale.com), which encrypts the
  traffic. The Shortcuts app refuses HTTPS with a certificate from your own
  certificate authority, even when the iPhone trusts it.

## Update, logs and stopping

```bash
git pull && ./voice_relay.py install                # update
journalctl --user -u voice-relay.service           # logs
systemctl --user disable --now voice-relay.service  # stop
```

## Tests

`./test_voice_relay.py` runs the tests with the real ffmpeg and a fake T3
server; it needs no `.env`.
