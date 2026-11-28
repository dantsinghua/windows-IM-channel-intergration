"""Order device writes on the collector event loop. Viewing needs no lease."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


class WriterChanged(RuntimeError):
    pass


class InputSession:
    retired = False


async def drain(operation):
    """Fence already dispatched writes without extending the caller's deadline."""
    current = _active.get()
    if current is None:
        return await operation
    task = asyncio.ensure_future(operation)
    state, _ = current
    state.dispatched.add(task)

    def finished(done):
        state.dispatched.discard(done)
        if not done.cancelled():
            done.exception()  # The caller may already have reported uncertainty.

    task.add_done_callback(finished)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # The writer queue still waits on 'dispatched', including real ADB
        # subprocesses continuing on a worker thread after cancellation.
        state.automatic = False
        raise


@dataclass
class _Device:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0
    human: object = None
    dispatched: set = field(default_factory=set)
    automatic: bool = False
    automatic_task: object = None


_active = ContextVar("qidian_device_writer", default=None)


def check_writer():
    permit = _active.get()
    if permit is not None and not permit[1]():
        raise WriterChanged("qidian_writer_changed")


class DeviceWriters:
    @asynccontextmanager
    async def writing(self, device, *, owner=None, takeover=False, valid=lambda: True):
        loop = asyncio.get_running_loop()
        devices = getattr(loop, "_qtrade_qidian_devices", None)
        if devices is None:
            devices = loop._qtrade_qidian_devices = {}
        state = devices.setdefault(device, _Device())
        active = _active.get()
        if active and active[0] is state:
            check_writer()
            yield
            return
        if isinstance(owner, InputSession) and owner.retired:
            if not takeover:
                raise WriterChanged("qidian_input_session_superseded")
            owner.retired = False
        if owner is not None and state.automatic and not takeover and not state.automatic_task.cancelling():
            # This frame belongs to a screen which the automated writer is
            # navigating. Never apply it to the screen left after that action.
            raise WriterChanged("qidian_stale_frame_during_navigation")
        if owner is None and state.human is not None:
            state.generation += 1
            state.human = None
        if owner is not None and state.human != owner:
            if isinstance(state.human, InputSession):
                state.human.retired = True
            state.human = owner
            state.generation += 1
        generation = state.generation
        async with state.lock:
            if state.dispatched:
                _, outstanding = await asyncio.wait(tuple(state.dispatched), timeout=30)
                if outstanding:
                    raise WriterChanged("qidian_previous_write_still_draining")
            lease_open = True
            def permitted():
                return lease_open and state.generation == generation and valid()

            token = _active.set((state, permitted))
            try:
                check_writer()
                if owner is None:
                    state.human = None
                    state.automatic = True
                    state.automatic_task = asyncio.current_task()
                yield
            finally:
                lease_open = False
                state.automatic = False
                state.automatic_task = None
                _active.reset(token)
