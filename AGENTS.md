# Working agreement

A voice relay from the iPhone Action Button to one T3 Code thread. How it
works, how to set it up and its options are in [README.md](README.md).

- `voice_relay.py` is a single Python uv script with inline metadata and only
  the standard library plus imageio-ffmpeg; keep it that way. No bash scripts.
- All configuration comes from the environment, which systemd loads from
  `~/.config/voice-relay/.env`. Every variable is in `.env.example` and in the
  options table of the README; keep the three in step.
- Secrets, tokens, thread ids and host names never go in git or in output.
