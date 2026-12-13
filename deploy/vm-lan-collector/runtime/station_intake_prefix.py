"""Keep the pinned collector's adjudication window; bound only new FIFO downloads."""
from contextvars import ContextVar
from dataclasses import dataclass
import time

from relay.file_gateway import FileGatewayError


@dataclass
class Prefix:
    mode: str
    limit: int
    started: float
    budget: int | None = None
    depth: int | None = None
    attempts: int = 0
    received: int = 0
    stage: str = "local-staging"
    fallback: bool = False
    empty_control_at: float | None = None


def install_intake_prefix(host):
    adapter = host.bridge.adapters["oss"]
    if getattr(adapter, "_station_intake_prefix", False):
        return
    poll, receive_only, receive = adapter.poll, adapter.receive_only, adapter._receive_one
    active = ContextVar("station_fifo_prefix", default=None)

    def report(batch):
        host.progress["intake_prefix"] = dict(mode=batch.mode, stage=batch.stage, depth=batch.depth,
            network_limit=batch.budget, sdk_limit=batch.limit, attempts=batch.attempts, received=batch.received,
            depth_query_failed=batch.fallback, elapsed_ms=round((time.monotonic()-batch.started)*1000))

    def receive_one():
        batch = active.get()
        if batch is None:
            return receive()
        if batch.budget is None:
            # FileGatewayTransport calls its first _receive_one under the
            # normal, exclusive download lock, after recovery of local files.
            batch.stage = "reading-depth"
            report(batch)
            try:
                depth = adapter.inbound.pending()
                if type(depth) is not int or depth < 0:
                    raise ValueError("invalid pending count")
                batch.depth = depth
                batch.budget = min(batch.limit, depth)
                # This fast path skips the SDK's download and its HTTP 204
                # handling. Only a real empty control FIFO proves a fresh poll.
                if depth == 0 and batch.mode == "normal" and getattr(adapter, "_tracking_control_poll", False):
                    batch.empty_control_at = adapter.clock()
            except (FileGatewayError, OSError, ValueError):
                # Unknown depth is not evidence of an empty FIFO. Preserve the
                # original limit/real-204 rule in this pass; no download retry.
                batch.fallback = True
                batch.budget = batch.limit
        if batch.attempts >= batch.budget:
            batch.stage = "prefix-complete"
            report(batch)
            return None  # End the loop without a network GET or a synthetic EMPTY row.
        batch.attempts += 1
        batch.stage = "downloading"
        report(batch)
        try:
            item = receive()
        except Exception:
            batch.stage = "download-error"
            report(batch)
            raise
        if item is None:
            batch.stage = "gateway-empty"
        else:
            batch.received += 1
            batch.stage = "prefix-complete" if batch.attempts == batch.budget else "file-stored"
        report(batch)
        return item

    def run(entry, mode, limit, **options):
        batch = Prefix(mode, limit, time.monotonic())
        marker = active.set(batch)
        # A failed or incomplete round cannot reuse an earlier drain proof.
        adapter.last_control_poll_ok = False
        try:
            result = entry(limit, **options)
            if batch.empty_control_at is not None:
                adapter.last_control_poll_at = batch.empty_control_at
                adapter.last_control_poll_ok = True
            return result
        except BaseException:
            adapter.last_control_poll_ok = False
            raise
        finally:
            report(batch)
            active.reset(marker)

    def poll_ready(limit=50, *, control_intake=False, allow_pending_intake=False):
        if control_intake is not True:
            adapter.last_control_poll_ok = False
            return poll(limit, control_intake=control_intake, allow_pending_intake=allow_pending_intake)
        return run(poll, "normal", limit, control_intake=True, allow_pending_intake=allow_pending_intake)

    def capture_only(limit=50):
        return run(receive_only, "receive-only", limit)

    adapter._receive_one, adapter.poll, adapter.receive_only = receive_one, poll_ready, capture_only
    adapter._station_intake_prefix = True
