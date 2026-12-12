#!/usr/bin/env python3
"""
Signal group <-> MeshCore channel bridge.

Relays text messages between one Signal group (via signal-cli's JSON-RPC
daemon) and one channel on a MeshCore companion radio connected over USB.

    Signal group  <->  signal-cli daemon (TCP)  <->  this script  <->  USB  <->  MeshCore radio

Configuration is read from environment variables (see bridge.env.example).
"""

import asyncio
import collections
import json
import logging
import os
import sys
import time

try:
    from meshcore import MeshCore, EventType
except ImportError:  # allows the pure helper functions to be tested without the library
    MeshCore = None
    EventType = None

log = logging.getLogger("bridge")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def _env(name, default=None, cast=str):
    value = os.environ.get(name, default)
    if value is None:
        sys.exit(f"Missing required setting: {name}")
    try:
        return cast(value)
    except ValueError:
        sys.exit(f"Bad value for {name}: {value!r}")


def _bool(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self):
        # Signal side
        self.signal_host = _env("SIGNAL_RPC_HOST", "127.0.0.1")
        self.signal_port = _env("SIGNAL_RPC_PORT", "7583", int)
        self.signal_group_id = _env("SIGNAL_GROUP_ID")  # base64 group id from `signal-cli listGroups`

        # MeshCore side
        self.serial_port = _env("MESHCORE_PORT", "/dev/ttyUSB0")
        self.baud = _env("MESHCORE_BAUD", "115200", int)
        self.channel_idx = _env("MESHCORE_CHANNEL", "1", int)

        # Behaviour
        # Bytes available for our text in one mesh message. The radio adds
        # "<node name>: " in front, and a channel text tops out around 160 bytes,
        # so keep this at roughly 150 minus the length of your bridge node's name.
        self.max_bytes = _env("MESH_MAX_BYTES", "130", int)
        self.max_parts = _env("MESH_MAX_PARTS", "4", int)          # long Signal messages are split up to this many parts
        self.send_interval = _env("MESH_SEND_INTERVAL", "6", float)  # seconds between mesh transmissions (airtime courtesy)
        self.queue_max = _env("MESH_QUEUE_MAX", "20", int)          # pending mesh sends before old ones are dropped
        self.mesh_prefix = _env("MESH_PREFIX", "")                  # e.g. "!mesh" -> only bridge Signal msgs starting with it
        self.name_max = _env("NAME_MAX_CHARS", "12", int)
        self.relay_own_sent = _env("RELAY_OWN_SENT", "true", _bool)  # bridge msgs sent from the primary phone (linked-device setup)
        self.log_content = _env("LOG_MESSAGE_CONTENT", "false", _bool)


# --------------------------------------------------------------------------
# Pure helpers (unit-tested in test_bridge.py)
# --------------------------------------------------------------------------

def utf8_len(text):
    return len(text.encode("utf-8"))


def truncate_bytes(text, limit):
    """Cut text to at most `limit` UTF-8 bytes without breaking a character."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def split_for_mesh(text, max_bytes, max_parts):
    """
    Split text into chunks that each fit in max_bytes (UTF-8), adding "(i/n) "
    markers when more than one chunk is needed. Prefers breaking at spaces.
    If the text needs more than max_parts chunks, the last one ends with "…".
    """
    text = " ".join(text.split())  # collapse newlines / runs of whitespace
    if not text:
        return []
    if utf8_len(text) <= max_bytes:
        return [text]

    marker_room = utf8_len(f"({max_parts}/{max_parts}) ")
    room = max_bytes - marker_room
    if room < 10:
        raise ValueError("MESH_MAX_BYTES is too small to split messages")

    chunks = []
    rest = text
    while rest and len(chunks) < max_parts:
        if utf8_len(rest) <= room:
            chunks.append(rest)
            rest = ""
            break
        piece = truncate_bytes(rest, room)
        cut = piece.rfind(" ")
        if cut > room // 2:  # break at a word boundary if it isn't too wasteful
            piece = piece[:cut]
        chunks.append(piece.rstrip())
        rest = rest[len(piece):].lstrip()

    if rest:  # ran out of parts: mark the last chunk as truncated
        ellipsis = "…"
        last = truncate_bytes(chunks[-1], room - utf8_len(ellipsis))
        chunks[-1] = last.rstrip() + ellipsis

    total = len(chunks)
    return [f"({i}/{total}) {c}" for i, c in enumerate(chunks, 1)]


def short_name(name, limit):
    name = " ".join((name or "?").split())
    return name if len(name) <= limit else name[: limit - 1] + "…"


def describe_attachments(attachments):
    """Turn Signal attachments into short text tags, since media can't cross the mesh."""
    tags = []
    for att in attachments or []:
        ctype = (att.get("contentType") or "").split("/")[0]
        tags.append({"image": "[photo]", "video": "[video]", "audio": "[voice/audio]"}.get(ctype, "[file]"))
    return " ".join(tags)


def signal_to_mesh_text(sender, body, attachments, cfg):
    """Build the mesh text for a Signal message, or None if it shouldn't be bridged."""
    body = (body or "").strip()
    if cfg.mesh_prefix:
        if not body.lower().startswith(cfg.mesh_prefix.lower()):
            return None
        body = body[len(cfg.mesh_prefix):].strip()
    extra = describe_attachments(attachments)
    content = " ".join(part for part in (body, extra) if part)
    if not content:
        return None
    return f"{short_name(sender, cfg.name_max)}: {content}"


def parse_signal_envelope(envelope, group_id, relay_own_sent):
    """
    Pull (sender, text, attachments, is_own) out of a signal-cli envelope if it
    is a message for our group; otherwise return None.
    """
    sender = (envelope.get("sourceName") or envelope.get("sourceNumber")
              or (envelope.get("sourceUuid") or "")[:8] or "?")

    data = envelope.get("dataMessage")
    is_own = False
    if not data:
        sync = envelope.get("syncMessage") or {}
        data = sync.get("sentMessage")
        if not data or not relay_own_sent:
            return None
        is_own = True

    group = data.get("groupInfo") or {}
    if group.get("groupId") != group_id:
        return None

    text = data.get("message")
    attachments = data.get("attachments") or []
    if not text and not attachments:
        return None  # reactions, typing, read receipts, group updates, etc.
    return sender, text or "", attachments, is_own


# --------------------------------------------------------------------------
# Signal side: signal-cli JSON-RPC over TCP
# --------------------------------------------------------------------------

class SignalClient:
    def __init__(self, cfg, on_message):
        self.cfg = cfg
        self.on_message = on_message
        self.writer = None
        self._next_id = 1
        # Texts we sent recently, so our own messages coming back as sync
        # messages aren't relayed to the mesh a second time.
        self.recent_sent = collections.deque(maxlen=50)

    async def run_forever(self):
        while True:
            try:
                reader, self.writer = await asyncio.open_connection(
                    self.cfg.signal_host, self.cfg.signal_port, limit=16 * 1024 * 1024)
                log.info("Connected to signal-cli at %s:%s", self.cfg.signal_host, self.cfg.signal_port)
                while True:
                    line = await reader.readline()
                    if not line:
                        raise ConnectionError("signal-cli closed the connection")
                    await self._handle_line(line)
            except (OSError, ConnectionError) as exc:
                log.warning("Signal connection problem: %s. Retrying in 10 s.", exc)
                self.writer = None
                await asyncio.sleep(10)

    async def _handle_line(self, line):
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return
        if "error" in msg:
            log.error("signal-cli error: %s", msg["error"].get("message"))
            return
        if msg.get("method") != "receive":
            return
        envelope = (msg.get("params") or {}).get("envelope") or {}
        parsed = parse_signal_envelope(envelope, self.cfg.signal_group_id, self.cfg.relay_own_sent)
        if not parsed:
            return
        sender, text, attachments, is_own = parsed
        if is_own and text in self.recent_sent:
            return  # this is a message the bridge itself posted
        await self.on_message(sender, text, attachments)

    async def send_group(self, text):
        if not self.writer:
            log.warning("Signal not connected; dropping message from mesh")
            return
        request = {
            "jsonrpc": "2.0",
            "method": "send",
            "params": {"groupId": self.cfg.signal_group_id, "message": text},
            "id": self._next_id,
        }
        self._next_id += 1
        self.recent_sent.append(text)
        self.writer.write((json.dumps(request) + "\n").encode("utf-8"))
        await self.writer.drain()


# --------------------------------------------------------------------------
# MeshCore side: companion radio over USB serial
# --------------------------------------------------------------------------

class MeshSide:
    def __init__(self, cfg, on_message):
        self.cfg = cfg
        self.on_message = on_message
        self.mc = None
        self.queue = collections.deque()
        self.queue_event = asyncio.Event()

    async def connect(self):
        self.mc = await MeshCore.create_serial(self.cfg.serial_port, self.cfg.baud)
        if self.mc is None:
            raise ConnectionError(f"Could not open MeshCore radio on {self.cfg.serial_port}")

        info = await self.mc.commands.get_channel(self.cfg.channel_idx)
        if info.type == EventType.ERROR:
            raise ConnectionError(f"Channel {self.cfg.channel_idx} not found on the radio")
        log.info("Connected to MeshCore radio on %s, channel %s (%s)",
                 self.cfg.serial_port, self.cfg.channel_idx, info.payload.get("channel_name", "?"))

        self.mc.subscribe(EventType.CHANNEL_MSG_RECV, self._on_channel_msg,
                          attribute_filters={"channel_idx": self.cfg.channel_idx})
        await self.mc.start_auto_message_fetching()

    async def _on_channel_msg(self, event):
        text = (event.payload or {}).get("text", "").strip()
        if text:
            # MeshCore channel text already looks like "NodeName: message"
            await self.on_message(text)

    def enqueue(self, text):
        for part in split_for_mesh(text, self.cfg.max_bytes, self.cfg.max_parts):
            if len(self.queue) >= self.cfg.queue_max:
                dropped = self.queue.popleft()
                log.warning("Mesh queue full; dropped oldest pending message (%d bytes)", utf8_len(dropped))
            self.queue.append(part)
        self.queue_event.set()

    async def sender_loop(self):
        """Send queued messages one at a time, spaced out to respect shared airtime."""
        last_send = 0.0
        while True:
            if not self.queue:
                self.queue_event.clear()
                await self.queue_event.wait()
                continue
            wait = self.cfg.send_interval - (time.monotonic() - last_send)
            if wait > 0:
                await asyncio.sleep(wait)
            text = self.queue.popleft()
            result = await self.mc.commands.send_chan_msg(self.cfg.channel_idx, text)
            last_send = time.monotonic()
            if result.type == EventType.ERROR:
                log.error("Radio rejected a message: %s", result.payload)
            elif self.cfg.log_content:
                log.info("-> mesh: %s", text)
            else:
                log.info("-> mesh: %d bytes", utf8_len(text))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if MeshCore is None:
        sys.exit("The 'meshcore' Python package is not installed (pip install meshcore).")
    cfg = Config()

    mesh = None
    signal = None

    async def from_signal(sender, text, attachments):
        mesh_text = signal_to_mesh_text(sender, text, attachments, cfg)
        if mesh_text:
            if cfg.log_content:
                log.info("Signal -> queue: %s", mesh_text)
            mesh.enqueue(mesh_text)

    async def from_mesh(text):
        if cfg.log_content:
            log.info("mesh -> Signal: %s", text)
        else:
            log.info("mesh -> Signal: %d bytes", utf8_len(text))
        await signal.send_group(f"[mesh] {text}")

    mesh = MeshSide(cfg, from_mesh)
    signal = SignalClient(cfg, from_signal)

    await mesh.connect()
    # If either loop crashes, exit so systemd restarts the whole bridge cleanly.
    await asyncio.gather(signal.run_forever(), mesh.sender_loop())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
