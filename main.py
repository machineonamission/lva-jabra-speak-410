"""Jabra Speak 410 peripheral controller for Linux Voice Assistant.

Drives the Speak 410's LED ring over USB HID to mirror the LVA voice pipeline
state and maps its hardware buttons to LVA peripheral API commands.

Volume is LVA's job: with LVA running `--enable-volume-hardware-sync 1` the
`volume_up`/`volume_down` commands are applied straight to the PipeWire sink,
so this controller never touches the sound server itself.

The mute button on this device only reports over HID while the device thinks
it is in a call (off-hook); outside of that the button is simply not
observable, which is a firmware limitation we accept.
"""

import asyncio
import json
import logging
import os
import time
from enum import Enum, IntFlag

import hid
import websockets
from websockets import ClientConnection

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.info

# --- CONFIGURATION ---
LVA_WS_URL = os.getenv("LVA_WS_URL", "ws://127.0.0.1:6055")

JABRA_VENDOR = 0x0B0E
# DO NOT filter by product ID: the Speak 410 exists in multiple hardware
# revisions with different USB product IDs (0x0412 and others), and a
# product filter silently breaks on the units that don't match. Enumerate by
# vendor (GN Netcom) only — this repo's tested units are Speak 410s.


def find_device_paths() -> list[bytes]:
    return [d["path"] for d in hid.enumerate(JABRA_VENDOR)]


def wait_for_device_paths() -> list[bytes]:
    """Block until a Speak 410 appears; the container waits quietly instead
    of crash-looping on a box the device is unplugged from."""
    paths = find_device_paths()
    if paths:
        return paths
    log(f"waiting for Jabra {JABRA_VENDOR:#x}:{JABRA_PRODUCT:#x}…")
    while not (paths := find_device_paths()):
        time.sleep(5)
    return paths


device_paths = wait_for_device_paths()
for path in device_paths:
    log(f"found Jabra at {path.decode()}")


class Telephony(IntFlag):
    hook_switch = 1 << 0
    line_busy_tone = 1 << 1
    speaker_phone = 1 << 2
    mute = 1 << 3
    flash = 1 << 4
    redial = 1 << 5
    speed_dial = 1 << 6
    phone_key_bit_0 = 1 << 7
    phone_key_bit_1 = 1 << 8
    phone_key_bit_2 = 1 << 9
    phone_key_bit_3 = 1 << 10
    # undocumented bit: observed while pressing hangup while LEDs are flashing
    button_7 = 1 << 11


class LEDs(IntFlag):
    off_hook = 1 << 0
    speaker = 1 << 1
    mute = 1 << 2
    ring = 1 << 3
    hold = 1 << 4
    microphone = 1 << 5
    # marked telephony and not LED, probably why it's a dupe of ring
    ringer = 1 << 6


class Volume(IntFlag):
    vol_down = 1 << 0
    vol_up = 1 << 1
    # host -> device echo; observed on our own mute handling
    mute = 1 << 2


class LEDState(IntFlag, Enum):
    default = 0
    three_green = LEDs.off_hook
    all_red = LEDs.mute | LEDs.off_hook
    ringing_and_flashing = LEDs.ring
    flashing = LEDs.ring | LEDs.off_hook
    partial_flash = LEDs.hold


class LVAEvent(str, Enum):
    """Events broadcast from LVA to peripheral clients."""

    WAKE_WORD_DETECTED = "wake_word_detected"
    STT_TEXT = "stt_text"
    LISTENING = "listening"
    TTS_TEXT = "tts_text"
    THINKING = "thinking"
    TTS_SPEAKING = "tts_speaking"
    TTS_FINISHED = "tts_finished"
    PIPELINE_ERROR = "pipeline_error"
    IDLE = "idle"
    MUTED = "muted"
    TIMER_TICKING = "timer_ticking"
    TIMER_UPDATED = "timer_updated"
    TIMER_RINGING = "timer_ringing"
    MEDIA_PLAYER_PLAYING = "media_player_playing"
    VOLUME_CHANGED = "volume_changed"
    VOLUME_MUTED = "volume_muted"
    ZEROCONF = "zeroconf"
    DISCONNECTED = "disconnected"


class LVACommand(str, Enum):
    """Commands accepted from peripheral clients."""

    START_LISTENING = "start_listening"
    MUTE_MIC = "mute_mic"
    UNMUTE_MIC = "unmute_mic"
    VOLUME_UP = "volume_up"
    VOLUME_DOWN = "volume_down"
    STOP_TIMER_RINGING = "stop_timer_ringing"
    STOP_MEDIA_PLAYER = "stop_media_player"
    STOP_PIPELINE = "stop_pipeline"


def bytelist(values: list[int]) -> str:
    return "[" + ", ".join(f"0x{b:02x}" for b in values) + "]"


lva_sock: None | ClientConnection = None
current_state: None | LVAEvent = None
muted: bool = False
buttons_locked: bool = False
last_jabra_write: LEDs | LEDState = LEDState.default
# time.perf_counter() of our most recent LED write; the device echoes its
# telephony state (a bare hook_switch bit) back at us ~20 ms after every
# write, which must not be mistaken for a button press.
last_led_write: float = 0.0
LED_ECHO_WINDOW = 1.0
blink_task: None | asyncio.Task = None
# Status handshake with LVA (docs/peripheral_api/v1.md): own status and LVA's
peripheral_status: str = "starting"
lva_status: None | str = None


class JabraSpeak:
    """One USB HID interface of a Speak 410. Survives hot-unplug/replug."""

    def __init__(self, path: bytes):
        self.path = path
        self.device = hid.device()
        self._open()

    def _open(self) -> None:
        self.device.open_path(self.path)
        self.device.set_nonblocking(True)

    async def _reopen(self) -> None:
        """Wait for any Speak 410 (possibly on a different port) and reopen."""
        while True:
            try:
                self.device.close()
            except Exception:
                pass
            await asyncio.sleep(1)
            paths = find_device_paths()
            if not paths:
                continue
            self.path = paths[0]
            try:
                self._open()
                log(f"jabra reopened at {self.path.decode()}")
                return
            except OSError as e:
                log(f"jabra reopen failed: {e}")

    async def read(self):
        while True:
            try:
                read_info = self.device.read(8)
                if read_info:
                    match read_info[0]:
                        case 0x03:
                            return Telephony(read_info[1] | read_info[2] << 8)
                        case 0x01:
                            return Volume(read_info[1])
                        case _:
                            log(f"packet {bytelist(read_info)} of unknown type")
                await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log(f"jabra read error: {e}")
                await self._reopen()

    async def write(self, button_state: LEDs | LEDState) -> None:
        state = int(button_state)
        try:
            await asyncio.to_thread(
                self.device.write,
                [0x03, state & 0xFF, (state >> 8) & 0xFF],
            )
        except Exception as e:
            log(f"jabra write failed: {e}")

    async def readloop(self) -> None:
        while True:
            event = await self.read()
            log(f"from jabra: {type(event).__name__} {event!r} 0b{int(event):b}")
            if isinstance(event, Telephony):
                if event == 0:
                    # bare state echo (e.g. after we write LEDState.default)
                    continue
                if (
                    event & ~Telephony.hook_switch == 0
                    and time.perf_counter() - last_led_write < LED_ECHO_WINDOW
                ):
                    log("ignored hook_switch state echo after our own LED write")
                    continue
                if (
                    # Hangup pressed during TTS playback
                    (
                        event & Telephony.flash
                        and last_jabra_write == LEDState.partial_flash
                    )
                    # button_7 (undocumented) fires when hangup is pressed while
                    # LEDs are flashing — covers wake word detected, thinking,
                    # and timer ringing; catch-all stop for active phases
                    or (event & Telephony.button_7)
                ):
                    log("jabra to lva: hangup detected")
                    if current_state == LVAEvent.MEDIA_PLAYER_PLAYING:
                        await write_to_lva(LVACommand.STOP_MEDIA_PLAYER)
                    else:
                        await write_to_lva(LVACommand.STOP_TIMER_RINGING)
                        await write_to_lva(LVACommand.STOP_PIPELINE)
                elif event & Telephony.mute:
                    log("jabra to lva: mute toggle detected")
                    await set_mute(not muted)
                # Call button while idle. Bare hook_switch state echoes from
                # our own LED writes are filtered out above.
                elif (
                    event & Telephony.hook_switch
                    and last_jabra_write == LEDState.default
                ):
                    log("jabra to lva: call button detected")
                    # If LVA glitches and we don't update the state machine,
                    # it will absolutely crap out.
                    await write_to_jabra(LEDState.flashing)
                    await write_to_lva(LVACommand.START_LISTENING)
                    asyncio.create_task(listening_bodge())
            elif isinstance(event, Volume):
                if event & Volume.vol_up:
                    log("jabra to lva: volume up detected")
                    await write_to_lva(LVACommand.VOLUME_UP)
                elif event & Volume.vol_down:
                    log("jabra to lva: volume down detected")
                    await write_to_lva(LVACommand.VOLUME_DOWN)
                elif event & Volume.mute:
                    log("jabra to lva: consumer control mute toggle detected")
                    await set_mute(not muted)


async def listening_bodge():
    """Fixes a bug where it can get stuck on wakeword detected."""
    await asyncio.sleep(0.5)
    if current_state == LVAEvent.WAKE_WORD_DETECTED:
        await write_to_lva(LVACommand.STOP_PIPELINE)
        await write_to_jabra(LEDState.three_green)


devices = [JabraSpeak(path) for path in device_paths]


async def write_to_jabra(state: LEDs | LEDState) -> None:
    global last_jabra_write, last_led_write
    log(f"to jabra: {state.name} 0b{int(state):b}")
    last_jabra_write = state
    last_led_write = time.perf_counter()
    await asyncio.gather(*(d.write(state) for d in devices))


async def write_to_lva(command: LVACommand, data: dict | None = None) -> None:
    if buttons_locked:
        log(f"to lva: buttons locked, ignoring {command}")
        return
    if not lva_sock:
        log(f"to lva: failed, no websocket ({command})")
        return
    message = json.dumps({"command": command.value} | ({"data": data} if data else {}))
    log(f"to lva: {message}")
    await lva_sock.send(message)


async def set_mute(m: bool, write_lva: bool = True) -> None:
    """Mirror mute state locally, on the LEDs, and (optionally) on LVA."""
    global muted
    if muted == m and write_lva is False:
        return
    muted = m
    if m:
        await asyncio.gather(
            write_to_jabra(LEDState.all_red),
            *([write_to_lva(LVACommand.MUTE_MIC)] if write_lva else []),
        )
    else:
        await asyncio.gather(
            write_to_jabra(LEDState.default),
            *([write_to_lva(LVACommand.UNMUTE_MIC)] if write_lva else []),
        )


async def pipeline_error() -> None:
    for _ in range(4):
        await write_to_jabra(LEDState.all_red)
        await asyncio.sleep(0.1)
        await write_to_jabra(LEDState.default)
        await asyncio.sleep(0.1)


async def disconnected_blink() -> None:
    """Blink the ring red while LVA or Home Assistant is unreachable."""
    global blink_task
    try:
        while True:
            await write_to_jabra(LEDState.all_red)
            await asyncio.sleep(0.5)
            await write_to_jabra(LEDState.default)
            await asyncio.sleep(0.5)
    finally:
        blink_task = None


def set_disconnected_blink(on: bool) -> None:
    """Start/stop the disconnected blink exactly once."""
    global blink_task
    if on and blink_task is None:
        blink_task = asyncio.create_task(disconnected_blink())
    elif not on and blink_task is not None:
        blink_task.cancel()
        blink_task = None


def set_status(status: str) -> None:
    global peripheral_status
    if status != peripheral_status:
        log(f"Peripheral status: {peripheral_status} -> {status}")
        peripheral_status = status


async def report_status(websocket: ClientConnection, status: str) -> None:
    set_status(status)
    await websocket.send(
        json.dumps({"command": "peripheral_status", "data": {"status": status}})
    )


def track_lva_status(status: str | None) -> None:
    global lva_status
    if status and status != lva_status:
        log(f"LVA status: {status}")
        lva_status = status
    set_disconnected_blink(status == "disconnected")


async def wsloop() -> None:
    global lva_sock, current_state, buttons_locked
    while True:
        try:
            async with websockets.connect(LVA_WS_URL) as websocket:
                log(f"connected to LVA at {LVA_WS_URL}")
                lva_sock = websocket
                # Status handshake: report started, register, then connected,
                # so LVA knows when everything is registered.
                await report_status(websocket, "started")
                await websocket.send(json.dumps({"command": "register_button_lock"}))
                await report_status(websocket, "connected")
                set_disconnected_blink(False)
                await write_to_jabra(LEDState.default)
                while True:
                    data = await websocket.recv()
                    log(f"from lva: {data}")
                    json_data = json.loads(data)
                    event_name = json_data["event"]
                    payload = json_data.get("data", {})
                    if event_name == "lva_status":
                        track_lva_status(payload.get("status"))
                        continue
                    if event_name == "snapshot":
                        track_lva_status(payload.get("lva_status"))
                        await set_mute(payload.get("muted", False), write_lva=False)
                        buttons_locked = payload.get("button_controls_locked", False)
                        continue
                    elif event_name == "button_lock_changed":
                        buttons_locked = payload.get("locked", False)
                        log(
                            f"Button controls {'locked' if buttons_locked else 'unlocked'}"
                        )
                        continue
                    try:
                        current_state = LVAEvent(event_name)
                    except ValueError:
                        log(f"current state is not a valid event: {event_name}")
                        continue
                    match current_state:
                        case LVAEvent.WAKE_WORD_DETECTED:
                            await write_to_jabra(LEDState.flashing)
                        case LVAEvent.LISTENING:
                            await write_to_jabra(LEDState.three_green)
                        case LVAEvent.THINKING:
                            await write_to_jabra(LEDState.flashing)
                        case LVAEvent.TTS_SPEAKING:
                            await write_to_jabra(LEDState.partial_flash)
                        case LVAEvent.TTS_FINISHED:
                            await write_to_jabra(LEDState.default)
                        case LVAEvent.PIPELINE_ERROR:
                            asyncio.create_task(pipeline_error())
                        case LVAEvent.IDLE:
                            await set_mute(False, write_lva=False)
                        case LVAEvent.MUTED:
                            await set_mute(payload.get("muted", True), write_lva=False)
                        case LVAEvent.TIMER_RINGING:
                            await write_to_jabra(LEDState.flashing)
                        case LVAEvent.TIMER_TICKING | LVAEvent.TIMER_UPDATED:
                            pass
                        case LVAEvent.MEDIA_PLAYER_PLAYING:
                            pass
                        case LVAEvent.VOLUME_CHANGED | LVAEvent.VOLUME_MUTED:
                            pass
                        case LVAEvent.ZEROCONF:
                            if payload.get("status") == "connected":
                                set_disconnected_blink(False)
                        case LVAEvent.DISCONNECTED:
                            set_disconnected_blink(True)
                        case event:
                            log(f"Unknown event: {event}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"lva connection lost: {e}")
            lva_sock = None
            set_status("disconnected")
            set_disconnected_blink(True)
            await asyncio.sleep(1)


async def main():
    async with asyncio.TaskGroup() as tg:
        tg.create_task(wsloop())
        for d in devices:
            tg.create_task(d.readloop())


asyncio.run(main())
