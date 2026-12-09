"""Mock LVA peripheral API server — a test bench for the Jabra controller.

Serves the v1 peripheral WebSocket API on 127.0.0.1:6055 (or $PORT), sends a
snapshot on connect, logs every command the controller sends, and lets you
inject events by typing on stdin.

    uv run dev/mock_lva.py
    LVA_WS_URL=ws://127.0.0.1:6055 uv run main.py

Stdin commands:
    wake | listening | thinking | tts | ttsdone | idle
    mute | unmute | disconnected | zeroconf
    volume <0..1> | volumemuted <0|1> | media
    snapshot              re-send a snapshot
    lock | unlock         toggle button controls lock
    quit
"""

import asyncio
import json
import logging
import os
import sys

import websockets

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.info

PORT = int(os.getenv("PORT", "6055"))

EVENTS = {
    "wake": ("wake_word_detected", {}),
    "listening": ("listening", {}),
    "thinking": ("thinking", {}),
    "tts": ("tts_speaking", {}),
    "ttsdone": ("tts_finished", {}),
    "idle": ("idle", {}),
    "mute": ("muted", {"muted": True}),
    "unmute": ("muted", {"muted": False}),
    "disconnected": ("disconnected", {}),
    "zeroconf": ("zeroconf", {"status": "connected"}),
    "media": ("media_player_playing", {}),
}

state = {"muted": False, "volume": 0.4, "locked": False}


def snapshot() -> str:
    return json.dumps(
        {
            "event": "snapshot",
            "data": {
                "muted": state["muted"],
                "volume": state["volume"],
                "ha_connected": True,
                "lva_status": "connected",
                "button_controls_locked": state["locked"],
            },
        }
    )


async def handle(websocket) -> None:
    log("controller connected")
    await websocket.send(snapshot())
    try:
        async for raw in websocket:
            msg = json.loads(raw)
            cmd = msg.get("command")
            log(f"← {raw}")
            if cmd == "mute_mic":
                state["muted"] = True
                await websocket.send(
                    json.dumps({"event": "muted", "data": {"muted": True}})
                )
            elif cmd == "unmute_mic":
                state["muted"] = False
                await websocket.send(
                    json.dumps({"event": "muted", "data": {"muted": False}})
                )
                await websocket.send(json.dumps({"event": "idle"}))
            elif cmd in ("volume_up", "volume_down"):
                step = 0.05 if cmd == "volume_up" else -0.05
                state["volume"] = min(1.0, max(0.0, state["volume"] + step))
                await websocket.send(
                    json.dumps(
                        {"event": "volume_changed", "data": {"volume": state["volume"]}}
                    )
                )
    except websockets.ConnectionClosed:
        pass
    finally:
        log("controller disconnected")


async def stdin_loop(clients: set) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)
    while True:
        line = (await reader.readline()).decode().strip()
        if not line:
            continue
        parts = line.split()
        word = parts[0].lower()
        if word in ("quit", "exit"):
            os._exit(0)
        if word == "snapshot":
            payload = snapshot()
        elif word == "lock":
            state["locked"] = True
            payload = json.dumps(
                {"event": "button_lock_changed", "data": {"locked": True}}
            )
        elif word == "unlock":
            state["locked"] = False
            payload = json.dumps(
                {"event": "button_lock_changed", "data": {"locked": False}}
            )
        elif word == "volume" and len(parts) > 1:
            state["volume"] = max(0.0, min(1.0, float(parts[1])))
            payload = json.dumps(
                {"event": "volume_changed", "data": {"volume": state["volume"]}}
            )
        elif word == "volumemuted" and len(parts) > 1:
            payload = json.dumps(
                {"event": "volume_muted", "data": {"muted": parts[1] == "1"}}
            )
        elif word in EVENTS:
            event, data = EVENTS[word]
            payload = json.dumps({"event": event, "data": data})
        else:
            log(f"unknown command: {word}")
            continue
        log(f"→ {payload}")
        for c in list(clients):
            await c.send(payload)


async def main() -> None:
    clients: set = set()

    async def handler(ws):
        clients.add(ws)
        try:
            await handle(ws)
        finally:
            clients.discard(ws)

    async with websockets.serve(handler, "127.0.0.1", PORT):
        log(f"mock LVA peripheral API on ws://127.0.0.1:{PORT}")
        await asyncio.gather(stdin_loop(clients))


asyncio.run(main())
