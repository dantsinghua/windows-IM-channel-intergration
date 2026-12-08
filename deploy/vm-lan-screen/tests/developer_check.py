"""Exercise the production HTTP/WS routes with synthetic video and a virtual input sink.

Run with Playwright's Chromium, ffmpeg (libx264) and OpenSSL installed.
The only network listener is a random loopback port. No Android device is used.
"""
import asyncio
import json
from pathlib import Path
import secrets
import ssl
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from playwright.async_api import async_playwright

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "app"))
import server
import device
from websockets.asyncio.client import connect
from websockets.datastructures import Headers


def check_gate(site, edge):
    def status(path, headers=()):
        req = SimpleNamespace(path=path, headers=Headers(headers))
        response = site.gate(None, req)
        return response.status_code if response else 101

    identity = [("X-QTrade-Edge", edge)]
    upgrade = [("Upgrade", "websocket"), ("Origin", server.ORIGIN)]
    assert all(status(p) == 403 for p in (*server.ASSETS, "/qtrade/live"))
    assert all(status(p, identity) == 200 for p in server.ASSETS)
    assert status("/qtrade/live", identity + upgrade) == 101
    assert status("/qtrade/live", identity + upgrade + [("Origin", server.ORIGIN)]) == 403
    assert status("/qtrade/live", identity + [("Upgrade", "websocket"), ("Origin", "https://other.invalid")]) == 403
    assert status("/qtrade/live", identity + identity + upgrade) == 403
    for path in ("/qtrade/adb", "/qtrade/shell", "/qtrade/../server.py", "/qtrade/live?serial=1"):
        assert status(path, identity) == 404


def check_input():
    assert device.input_bytes({"type": "text", "text": "A"}, 720, 1280) == [b"\x01\0\0\0\x01A"]
    sample = "联测".encode()
    assert device.input_bytes({"type": "text", "text": "联测"}, 720, 1280) == [
        struct.pack(">BQBI", 9, 0, 1, len(sample)) + sample
    ]
    assert len(device.input_bytes({"type": "key", "key": "Back"}, 720, 1280)) == 2
    invalid = [
        {"type": "adb", "args": ["shell"]}, {"type": "text", "text": "a\nb"},
        {"type": "key", "key": "POWER"}, {"type": "text", "text": "x", "serial": "other"},
        {"type": "touch", "action": "down", "pointer": 1, "x": float("nan"), "y": 0},
    ]
    for msg in invalid:
        try:
            device.input_bytes(msg, 720, 1280)
        except ValueError:
            continue
        raise AssertionError("invalid input accepted")


def make_fixtures(folder):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj",
                    "/CN=infra.greydan.xin", "-keyout", str(folder / "key.pem"),
                    "-out", str(folder / "cert.pem"), "-days", "1"], check=True, timeout=20,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=red:s=320x480:r=1", "-frames:v", "1", "-c:v", "libx264",
                    "-tune", "zerolatency", "-preset", "ultrafast", "-f", "h264", str(folder / "frame.h264")],
                   check=True, timeout=20)


async def browser_check(site, edge, folder):
    packets = []
    frame = (folder / "frame.h264").read_bytes()

    class InputSink:
        def write(self, value):
            packets.append(value)

        async def drain(self):
            pass

    class Display(device.DeviceSession):
        async def open(self):
            self.width, self.height = 320, 480
            self.ctrl = InputSink()

        async def send_video(self, ws):
            await ws.send(json.dumps({"width": self.width, "height": self.height}))
            timestamp = 0
            while True:
                await ws.send(struct.pack(">BQ", 1, timestamp) + frame)
                timestamp += 100000
                await asyncio.sleep(.1)

        async def monitor_control(self):
            await asyncio.Future()

    def test_edge(connection, request):
        request.headers["X-QTrade-Edge"] = edge
        return site.gate(connection, request)

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(folder / "cert.pem", folder / "key.pem")
    server.DeviceSession = Display
    try:
        async with server.serve(site.live, "127.0.0.1", 0, process_request=test_edge,
                                ssl=tls, compression=None, close_timeout=1) as endpoint:
            port = endpoint.sockets[0].getsockname()[1]
            resolve = f"MAP infra.greydan.xin:443 127.0.0.1:{port},MAP * ~NOTFOUND"
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(args=[
                    "--no-proxy-server", "--host-resolver-rules=" + resolve, "--ignore-certificate-errors"
                ])
                try:
                    page = await browser.new_page(ignore_https_errors=True)
                    await page.goto(server.ORIGIN + "/qtrade/")
                    await page.get_by_role("status").filter(has_text="已连接").wait_for(timeout=20000)
                    canvas = page.locator("canvas")
                    assert await canvas.evaluate("""c => c.width === 320 && c.height === 480
                        && c.getContext('2d').getImageData(10,10,1,1).data[0] > 200""")
                    local_tls = ssl.create_default_context()
                    local_tls.check_hostname = False
                    local_tls.verify_mode = ssl.CERT_NONE
                    async with connect(f"wss://127.0.0.1:{port}/qtrade/live", origin=server.ORIGIN,
                                       ssl=local_tls, proxy=None) as second:
                        await second.wait_closed()
                        assert second.close_code == 4410

                    await canvas.click(position={"x": 30, "y": 45})
                    await page.keyboard.type("x")
                    await page.get_by_role("button", name="输入文字").click()
                    await page.get_by_role("textbox").fill("联测")
                    await page.get_by_role("button", name="输入到设备").click()
                    await page.get_by_role("button", name="返回", exact=True).click()
                    await canvas.hover()
                    await page.mouse.wheel(0, 120)
                    for _ in range(30):
                        if {0, 1, 2, 3, 9} <= {p[0] for p in packets}:
                            break
                        await asyncio.sleep(.1)
                    assert {0, 1, 2, 3, 9} <= {p[0] for p in packets}
                    await page.close()
                    for _ in range(30):
                        if not site.lock.locked():
                            break
                        await asyncio.sleep(.1)
                    assert not site.lock.locked()
                    page = await browser.new_page(ignore_https_errors=True)
                    await page.goto(server.ORIGIN + "/qtrade/")
                    await page.get_by_role("status").filter(has_text="已连接").wait_for(timeout=20000)
                finally:
                    await browser.close()
    finally:
        server.DeviceSession = device.DeviceSession


async def main():
    edge = secrets.token_hex(32)
    site = server.ScreenSite(edge)
    check_gate(site, edge)
    check_input()
    with TemporaryDirectory(prefix="qtrade-screen-test-") as name:
        folder = Path(name)
        make_fixtures(folder)
        await browser_check(site, edge, folder)
    print("PASS: auth, origin, routes, H.264 pixels, touch, wheel, key, Unicode, navigation, exclusivity, reconnect")


if __name__ == "__main__":
    asyncio.run(main())
