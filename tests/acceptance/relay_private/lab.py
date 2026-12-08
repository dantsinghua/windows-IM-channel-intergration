"""Synthetic account, disk-backed collector and two in-memory file queues."""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace

from relay.gateway_paths import CONTRACT, InstitutionKeys
from relay.protocol import Codec, digest, envelope
from server.receiver_ledger import account_lock

from qtrade_agent.bus.bus import Bus
from qtrade_agent.config import AgentConfig
from qtrade_agent.events import Events
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from qtrade_agent.store.store import Store


SLOT = "qd18"
UID = "880000081"
PEER = "880000082"
OTHER = "880000083"
BODY = "合成\n两行\t全角　Ａ🙂"
NOW = 1_800_000_000


class Queue:
    def __init__(self, name):
        self.queue_identity = name
        self.files = deque()
        self.uploaded = []

    def upload(self, name, content):
        item = SimpleNamespace(name=name, content=bytes(content))
        self.uploaded.append(item)
        self.files.append(item)
        return {"file_key": f"memory-{len(self.uploaded)}"}

    def download(self):
        return self.files.popleft() if self.files else None

    def pending(self):
        return len(self.files)


class Clock:
    def __init__(self):
        self.now = NOW
        self.origin = time.monotonic()

    def __call__(self):
        return self.now + time.monotonic() - self.origin

    def millis(self):
        return int(self() * 1000)


class Lab:
    def __init__(self, tmp_path, *, channel="qidian", adapter=None, queue_max=4):
        self.root = tmp_path
        self.clock = Clock()
        self.channel = channel
        self.slot = SLOT if channel == "qidian" else "wx18"
        self.queues = {}
        self.counts = defaultdict(int)
        self.keys = InstitutionKeys("offline-inst", "offline-owner", b"k"*32, b"s"*32)
        cfg = AgentConfig()
        self.config = replace(cfg, bus=replace(cfg.bus, send_min_interval_ms=0, send_rand_extra_ms=0,
            confirm_timeout_qidian_ms=60, confirm_timeout_wechat_ms=60, queue_max_per_account=queue_max),
            qidian=replace(cfg.qidian, confirm_poll_interval_ms=10))
        self.adapter = adapter
        self.open()

    def open(self):
        self.store = Store(str(self.root / "agent.db"), clock=self.clock.millis).open()
        self.store.ensure_account(self.slot, self.channel, state="running", self_uid=UID)
        self.bus = Bus(store=self.store, events=Events(self.store), cfg=self.config, clock=self.clock.millis,
                       adapters={self.channel: self.adapter} if self.adapter else {})
        self.owner = InstitutionCollectorHost(store=self.store, bus=self.bus, loop=asyncio.get_running_loop(),
            keys=self.keys, config={"workbench_name": "offline-lab"}, settings=SimpleNamespace(workbench_id="desk-a"),
            data_dir=self.root, legacy_inbox_disabled=lambda: True,
            friends_provider=None, organization_provider=None, clock=self.clock,
            client_factory=lambda path: self.queues.setdefault(path, Queue(path)))
        # Use the same composition root as reconcile_accounts. Drive run_once explicitly
        # so a periodic task cannot race deliberate crash and clock boundaries.
        self.locks = ExitStack()
        directory = self.keys.binding(self.owner.workbench, "directory")
        self.owner._lease = account_lock(self.owner.root / "collector-worker", directory, blocking=False)
        self.locks.enter_context(self.owner._lease)
        self.owner.active = True
        self.host = self.owner._make_host(self.store.get_account(self.slot))
        self.owner.hosts[(self.slot, UID)] = self.host
        self.host._active = True
        self.host._replay()
        self.bridge, self.ledger, self.port = self.host.bridge, self.host.ledger, self.host.port
        self.tx = self.bridge.adapters["oss"]
        self.binding = self.ledger.binding
        self.codec = Codec(self.binding, clock=self.clock)

    async def close(self):
        try:
            await self.host.stop()
            await self.bus.close()
            self.store.close()
        finally:
            self.owner.active = False
            self.owner._lease = None
            self.locks.close()

    async def reopen(self):
        await self.close()
        self.open()

    def command(self, key, *, peer=PEER, text=BODY, lifetime=120, **options):
        data = dict(command_id=key, kind="send_text", op="send_text", peer_id=peer, text=text,
                    account_uid=UID, owner_user_id=self.binding.owner_user_id,
                    workbench_id=self.binding.workbench_id, business_version="2.2", source_watermark=0,
                    account_epoch=0, content_hash=digest(text), transport="oss", control_version=1,
                    expires_at=self.clock()+lifetime)
        if self.channel != "qidian":
            data["channel"] = self.channel
        return {**data, **options}

    def enqueue(self, kind, payload, *, lifetime=120, message_id=None):
        identity = {}
        if kind in ("command", "query", "cancel", "receipt"):
            identity = {k: payload[k] for k in ("command_id", "peer_id", "content_hash", "control_version")}
        expires = payload["expires_at"] if kind == "command" else self.clock()+lifetime
        env = envelope(self.binding, kind, payload, message_id=message_id or f"file-{len(self.tx.inbound.uploaded)}",
                       created_at=self.clock(), expires_at=expires, **identity)
        self.tx.inbound.upload("synthetic.bin", self.codec.pack(env))
        return env

    def manifest(self, context, version, *, lifetime=120):
        return self.enqueue("manifest", dict(contract=CONTRACT, op="activate_context", context_id=context,
                            context_version=version), lifetime=lifetime)

    def receipts(self, key):
        result = []
        for item in self.tx.outbound.uploaded:
            env = self.codec.unpack_owned(item.content, allow_expired=True)
            if env["kind"] == "receipt" and env["command_id"] == key:
                result.append((env["message_id"], env["payload"]))
        return result

    def confirmed(self, command):
        key = command["command_id"]
        self.counts[key] += 1
        return {"status": "sent", "evidence": "device-transaction:" + key, "native_id": "qd:" + key,
                "executed_at": self.clock()}


class Crash(BaseException):
    """An abrupt process boundary that normal exception handlers must not absorb."""
