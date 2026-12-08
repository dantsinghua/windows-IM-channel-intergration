"""Disposable mutual-TLS file carrier for the VM station developer test."""
from collections import defaultdict, deque
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ssl
import subprocess
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


@contextmanager
def gateway(root, *, reject_upload=None):
    cert, key = root / "client.crt", root / "client.key"
    subprocess.run([
        "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-days", "1", "-keyout", str(key), "-out", str(cert),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15)
    cert.chmod(0o600)
    key.chmod(0o600)
    queues = defaultdict(deque)
    lock = Lock()
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b"", **headers):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def handle_file(self):
            target = urlsplit(self.path)
            path = parse_qs(target.query)["path"][0]
            assert self.connection.getpeercert() and self.headers["accesstoken"]
            with lock:
                calls.append((target.path, path))
                queue = queues[path]
                if target.path == "/api/files/pending":
                    self.reply(200, json.dumps({"pending": len(queue)}).encode())
                elif target.path == "/api/files/download":
                    if queue:
                        name, blob = queue.popleft()
                        self.reply(200, blob, **{"Content-Type": "application/octet-stream",
                                                "Content-Disposition": f'attachment; filename="{name}"'})
                    else:
                        self.reply(204)
                elif target.path == "/api/files/upload":
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                    mime = f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode() + body
                    part, = BytesParser(policy=policy.default).parsebytes(mime).iter_parts()
                    name = part.get_filename()
                    content = part.get_payload(decode=True)
                    failure = reject_upload(path, name, content) if reject_upload is not None else None
                    if failure == "before":
                        self.reply(503)
                        return
                    queue.append((name, content))
                    if failure == "after":
                        self.reply(503)
                        return
                    self.reply(200, json.dumps({"file_key": str(uuid4()), "file_name": name}).encode())
                else:
                    self.reply(404)

        do_GET = do_POST = handle_file

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_verify_locations(str(cert))
    tls.load_cert_chain(str(cert), str(key))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{server.server_port}", calls
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
