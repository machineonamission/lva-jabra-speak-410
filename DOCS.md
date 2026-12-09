# Jabra Speak 410

<img src="image.png" width="300">

Peripheral controller for the [Jabra Speak 410](https://www.jabra.com/business/speakerphones/jabra-speak-series/jabra-speak-410) USB speakerphone, running alongside the Linux Voice Assistant (LVA) container.

The controller connects to the Jabra Speak 410 via USB HID, drives its LED ring to reflect the current assistant state, and maps its hardware buttons to LVA commands over the [peripheral API](https://github.com/OHF-Voice/linux-voice-assistant/blob/main/docs/peripheral_api/readme.md).

**Credit:** This integration was written by [@machineonamission](https://github.com/machineonamission). Source repository: [machineonamission/lva-jabra-speak-410](https://github.com/machineonamission/lva-jabra-speak-410).

> **This board connects over USB** — no GPIO, no SPI, no HAT required. It works on any Linux host.

[Demo Video](./demo.mp4)

---

## Hardware

| Component | Details |
|---|---|
| Connection | USB (Vendor `0x0b0e`, Product `0x0412`) |
| Microphone | 360° omni, enumerates as USB audio |
| Speaker | Built-in 360° speaker |
| LED ring | Integrated ring (state-driven via USB HID) |
| Buttons | Call / hang-up, mute, volume up, volume down |

---

## LED states

The Jabra Speak 410 has an internal telephony state machine that maps LED patterns to button behaviour. The controller uses this to mirror the assistant state:

| LVA state | LED pattern | Description |
|---|---|---|
| Idle | Off | Default state |
| Wake word detected | Flashing | Ring flashes |
| Listening | 3 green | Ring solid green |
| Thinking | Flashing | Ring flashes |
| TTS speaking | Partial flash | Ring partially flashing |
| TTS finished | Off | Returns to default |
| Muted | All red | Entire ring solid red |
| Pipeline error | Red flash (×4) | Ring rapidly flashes red then returns to off |
| Timer ringing | Flashing | Ring flashes |
| No LVA/HA connection | Red blink | Ring blinks red until the connection is back |

> **Note:** The Jabra Speak 410 is a telephony device with a fixed firmware state machine. The LED patterns are constrained by its HID protocol — custom per-pixel colours are not possible.

---

## Button behaviour

### Call button
Starts listening when idle (sends `start_listening`).

### Hang-up / flash button
| Current state | Command sent |
|---|---|
| Timer ringing | `stop_timer_ringing` |
| Wake word / listening / thinking / TTS speaking | `stop_pipeline` |
| Music / media playing | `stop_media_player` |

### Volume Up/Down buttons
Send `volume_up` / `volume_down` to LVA on every press (step size: LVA's `--peripheral-volume-step`, default 5 %). With LVA started with `--enable-volume-hardware-sync 1` ([PR #726](https://github.com/OHF-Voice/linux-voice-assistant/pull/726)), that volume **is** the PipeWire sink volume — synced in both directions, so a change from LVA, Home Assistant, or the Jabra itself all agree. Without the flag the buttons just set LVA's internal volume.

### Mute button
Toggles microphone mute (sends `mute_mic` / `unmute_mic`).

> **Mute button caveat:** The Jabra Speak 410 only reports the mute button over HID while it believes it is in an active call (after the call button has been pressed). When the device is idle, a mute press is simply not observable — this is a firmware limitation. The LED mute state is mirrored from LVA regardless.

### Disabling button controls from Home Assistant

On connect, the controller registers a **Disable button controls** switch
with LVA, which appears on the device page as
`switch.<satellite>_disable_button_controls` (off by default).

When turned **on** in Home Assistant, the call/hang-up button, volume
buttons, and mute button all stop sending commands to LVA. When turned
**off**, normal button behavior resumes immediately.

The lock state is persisted by LVA across restarts. On (re)connect, the
controller reads the current value from the `snapshot` event's
`button_controls_locked` field.

---

## Device quirks (as observed on real hardware)

- **State echoes after every LED write.** The device pushes a telephony state
  packet ~20 ms after any LED write — usually a bare `hook_switch` bit or a
  zero packet. A bare `hook_switch` is indistinguishable from a real call-button
  press, so the controller ignores hook-switch-only packets for 1 s after each
  write it performs.
- The device is a full USB audio + HID device; the HID control interface is
  interface 3 (`bInterfaceNumber=3`), which hidapi uses. Interfaces 1/2 are the
  UAC audio streams and are left to the kernel driver.

---

## Installation

### Step 1 — Add udev rule

Run once on the **host** (required — without it the controller dies at startup
with `OSError: open failed`, because userspace needs write access to
`/dev/bus/usb`):

```bash
sudo tee /etc/udev/rules.d/99-jabra.rules << 'EOF'
SUBSYSTEM=="usb", ATTR{idVendor}=="0b0e", MODE="0666"
EOF
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Verify the device is visible and the rule applied:

```bash
lsusb | grep 0b0e
# Example: Bus 001 Device 007: ID 0b0e:0412 GN Netcom ...
```

On NixOS, put the same rule in `services.udev.extraRules` instead.

### Step 2 — Configure LVA to use the Jabra microphone

The Jabra Speak 410 enumerates as a standard USB audio device. Pass the device to LVA:

```bash
--audio-input-device "Jabra SPEAK 410"
```

Or in LVA's compose environment:

```yaml
environment:
  - AUDIO_INPUT_DEVICE=Jabra SPEAK 410
```

For volume-button support also start LVA with `--enable-volume-hardware-sync 1`
(see PR #726; when unmerged, the flag is simply not available yet).

### Step 3 — Start

#### Option A — Run with Docker Compose (recommended)

Use [`compose.yml`](compose.yml) from this repo, then:

```bash
docker compose up -d
docker compose logs -f
```

#### Option B — Run directly with Python

```bash
uv sync
export LVA_WS_URL=ws://localhost:6055
uv run main.py
```

To make it persistent across reboots:

```
mkdir -p ~/.config/systemd/user/
nano ~/.config/systemd/user/jabra-lva.service
```

```
[Unit]
Description=Jabra Speak 410 LVA Controller
After=network.target

[Service]
Type=simple
WorkingDirectory=%h/lva-jabra-speak-410
ExecStart=%h/lva-jabra-speak-410/.venv/bin/python main.py
Restart=always
RestartSec=5
Environment="LVA_WS_URL=ws://localhost:6055"

[Install]
WantedBy=default.target
```

Enable and start service

```
systemctl --user daemon-reload
systemctl --user enable jabra-lva
systemctl --user start jabra-lva
```

---

## Configuration

| Variable | Default | Description |
|---|---|---|
| `LVA_WS_URL` | `ws://127.0.0.1:6055` | LVA peripheral API WebSocket URL |

That's all. No volume or sound-server configuration — LVA owns the sink
volume when `--enable-volume-hardware-sync 1` is set on the LVA side.

If LVA runs on a different machine, set `LVA_WS_URL=ws://<lva-host>:6055` and
start LVA with `PERIPHERAL_HOST=0.0.0.0` (the peripheral API binds to
localhost by default and has no authentication — only expose it on a trusted
network).

---

## Drivers summary

| Component | Driver needed | How |
|---|---|---|
| Jabra HID (LEDs + buttons) | udev rule | `99-jabra.rules` on host |
| Microphone + speaker (USB audio) | **None** | Enumerates as a USB audio device automatically |

---

## Known limitations

**Mute button detection** only works while the device thinks it is in a call — the firmware does not report mute presses when idle, and there is no known workaround short of custom firmware.

**LED pattern constraints** — The Jabra Speak 410 firmware enforces a telephony state machine. LED patterns are limited to what the device's HID protocol supports; custom animations or per-pixel colour control are not possible.

---

## Troubleshooting

### Device not found at startup

1. Confirm `lsusb | grep 0b0e` shows the device.
2. Check the udev rule is applied: `ls -l /dev/bus/usb/<bus>/<device>` should show mode `0666`.
3. The controller reopens the device automatically on hot-plug; a restart is not required after replugging.

### `OSError: open failed` in the logs

The udev rule is missing or not applied. Re-run Step 1 and replug.

### LVA not reachable

1. Confirm LVA is running and port 6055 is open: `nc -zv <lva-host> 6055`.
2. With `network_mode: host`, `localhost` resolves to the host itself.
3. If LVA is on a different machine, change `LVA_WS_URL` to its address and
   start LVA with `PERIPHERAL_HOST=0.0.0.0`.

### Buttons do nothing / fire twice

Check the logs for `ignored hook_switch state echo` lines. The device echoes
state after LED writes; if genuine presses are being swallowed, they are
happening within 1 s of an LED change — see device quirks above.

### Testing without a live LVA

Use [`dev/mock_lva.py`](dev/mock_lva.py) — see README.md.
