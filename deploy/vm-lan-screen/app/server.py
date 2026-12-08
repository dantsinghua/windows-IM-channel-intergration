"""The authenticated public proxy is the only client trusted to forward requests."""
import asyncio
from contextlib import nullcontext
import hmac
import logging
import os
from pathlib import Path
import signal
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "websockets.zip"))
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response
from device import DeviceSession, DeviceUnavailable

ORIGIN = "https://infra.greydan.xin"
ASSETS = {"/qtrade/": ("index.html", "text/html; charset=UTF-8"),
          "/qtrade/style.css": ("style.css", "text/css; charset=UTF-8"),
          "/qtrade/app.js": ("app.js", "text/javascript; charset=UTF-8")}
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self' wss://infra.greydan.xin; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def response(code, reason, body=b"", mime="text/plain"):
    headers = Headers({"Content-Type": mime, "Content-Length": str(len(body)), "Connection": "close",
                       "Cache-Control": "no-store", "X-Content-Type-Options":"nosniff",
                       "Content-Security-Policy": CSP, "Referrer-Policy":"no-referrer"})
    return Response(code, reason, headers, body)


class ScreenSite:
    def __init__(self, edge, device_gate=None):
        if len(edge) < 32 or not edge.isascii():
            raise ValueError("invalid edge credential")
        self.edge = edge
        self.lock = asyncio.Lock()
        self.device_gate = device_gate

    def gate(self, connection, req):
        supplied = req.headers.get_all("X-QTrade-Edge")
        if len(supplied) != 1 or not supplied[0].isascii() or not hmac.compare_digest(supplied[0], self.edge):
            return response(403, "Forbidden")
        if req.path in ASSETS and not req.headers.get_all("Upgrade"):
            name, mime = ASSETS[req.path]
            return response(200, "OK", (ROOT / name).read_bytes(), mime)
        if req.path != "/qtrade/live":
            return response(404, "Not Found")
        if req.headers.get_all("Origin") != [ORIGIN]:
            return response(403, "Forbidden")
        if [v.lower() for v in req.headers.get_all("Upgrade")] != ["websocket"]:
            return response(400,"WebSocket Required")
        return None

    async def live(self, ws):
        if self.lock.locked():
            await ws.close(4410, "Device in use")
            return
        async with self.lock, (self.device_gate.foreground() if self.device_gate else nullcontext()):
            if getattr(ws, "close_code", None) is not None:
                return
            session = DeviceSession()
            tasks = []
            try:
                opening = asyncio.create_task(asyncio.wait_for(session.open(), 25))
                disconnected = asyncio.create_task(ws.wait_closed())
                tasks = [opening, disconnected]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if disconnected.done():
                    return
                opening.result()
                tasks = [disconnected] + [asyncio.create_task(job) for job in (
                    session.send_video(ws), session.receive_input(ws), session.monitor_control())]
                finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in finished:
                    task.result()
            except ConnectionClosed:
                pass
            except (OSError, asyncio.TimeoutError, DeviceUnavailable, asyncio.IncompleteReadError):
                await ws.close(4503,"Device unavailable")
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await session.close()


async def main():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "edge"
    gate_root = os.environ.get("QTRADE_UI_GATE_DIR")
    device_gate = None
    if gate_root:
        sys.path.insert(0, "/opt/qtrade/ui-gate")
        from gate import DeviceGate
        device_gate = DeviceGate(gate_root)
    site = ScreenSite(credentials.read_text("ascii").strip(), device_gate)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM,signal.SIGINT):
        loop.add_signal_handler(sig,stop.set)
    with device_gate.screen_server() if device_gate else nullcontext():
        async with serve(site.live, "127.0.0.1", 18088, process_request=site.gate, compression=None,
                         max_size=8192, max_queue=16, ping_interval=20, ping_timeout=15, close_timeout=2,
                         server_header=None, logger=logging.getLogger("qtrade.screen.transport")):
            await stop.wait()


if __name__ == "__main__":
    asyncio.run(main())
