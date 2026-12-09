# LVA + Jabra Speak 410

https://github.com/user-attachments/assets/edbfcc84-8e09-4f04-b039-65113ec8f7ae

## NOTE

This uses [the LVA peripheral API](https://github.com/OHF-Voice/linux-voice-assistant/blob/main/docs/peripheral_api/readme.md),
which has been merged into LVA main. For **volume control** (the volume
buttons driving the PipeWire sink instead of LVA's internal players) LVA must
run with `--enable-volume-hardware-sync 1` — that is
[PR #726](https://github.com/OHF-Voice/linux-voice-assistant/pull/726) (based
on my earlier #272, rebuilt by the maintainers), currently unmerged. Without
it the volume buttons still work — they just set LVA's own volume, which HA
also sees.

## setup

see [DOCS.md](DOCS.md)

### peripheral api

make sure LVA exposes port `6055` (peripheral API) and that this image can read that port

env variable `LVA_WS_URL` is the peripheral API URL. defaults to `ws://127.0.0.1:6055`, which should work if LVA runs on
the same machine and ports are exposed

### hidapi

this image mostly relies on [`hidapi`](https://pypi.org/project/hidapi/) to read/write LEDs/buttons, which means you
need to add `/dev/bus/usb` as a device and a udev rule giving userspace write
access (see DOCS.md — without it the controller dies with `OSError: open failed`)

## internal workings

the jabra speak is bizarre, it's this god awful internal telephony state machine, and many buttons change their behavior
based on its percieved LED state (i guess to make it work better as plug-and-play). there are weird USB HID endpoints of
a ton of just Bytes, but i don't know how they work (any attempts jsut crash the thing). not sure if anything short of
custom firmware could override its behavior.

one more quirk: the device **echoes its telephony state back after every LED
write** — a bare `hook_switch` bit ~20 ms after we write, which looks exactly
like a call-button press. the controller ignores those state echoes for a
second after every write.

## dev

`dev/mock_lva.py` is a fake LVA peripheral API for testing against real
hardware without a live LVA (or HA) — it logs every command the controller
sends and lets you inject events from the keyboard:

```bash
uv run dev/mock_lva.py                      # terminal 1
LVA_WS_URL=ws://127.0.0.1:6055 uv run main.py   # terminal 2
# in terminal 1: wake, listening, thinking, tts, ttsdone, idle,
#                mute, unmute, disconnected, zeroconf, lock, unlock, quit
```
