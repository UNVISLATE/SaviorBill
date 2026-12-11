import argparse
import json
import shutil
import ssl
import subprocess
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--directory", required=True)
args = parser.parse_args()
root = Path(args.directory)
if root.exists():
    shutil.rmtree(root)
root.mkdir(parents=True)
events_path = root / "events.jsonl"
events_lock = threading.Lock()


def run(*command):
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def log_event(event):
    with events_lock:
        with events_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, sort_keys=True) + "\n")


def make_ca(name):
    key = root / f"{name}.key"
    cert = root / f"{name}.pem"
    run(
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-sha256", "-days", "2", "-subj", f"/CN={name}",
        "-keyout", str(key), "-out", str(cert),
    )
    return key, cert


leaf_key = root / "leaf.key"
run("openssl", "genrsa", "-out", str(leaf_key), "2048")
trusted_key, trusted_ca = make_ca("trusted-ca")
unknown_key, unknown_ca = make_ca("unknown-ca")


def issue(name, ca_key, ca_cert, cn, san=None):
    csr = root / f"{name}.csr"
    cert = root / f"{name}.pem"
    run(
        "openssl", "req", "-new", "-key", str(leaf_key), "-subj", f"/CN={cn}",
        "-out", str(csr),
    )
    command = [
        "openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca_cert),
        "-CAkey", str(ca_key), "-CAcreateserial", "-sha256", "-days", "2",
        "-out", str(cert),
    ]
    if san is not None:
        ext = root / f"{name}.ext"
        ext.write_text(
            "basicConstraints=CA:FALSE\n"
            "extendedKeyUsage=serverAuth\n"
            f"subjectAltName={san}\n",
            encoding="utf-8",
        )
        command.extend(["-extfile", str(ext)])
    run(*command)
    return cert


good_cert = issue(
    "good", trusted_key, trusted_ca, "localhost",
    "DNS:localhost,IP:127.0.0.1,IP:0:0:0:0:0:0:0:1",
)
wrong_cert = issue("wrong", trusted_key, trusted_ca, "localhost", "DNS:wrong.example.test")
unknown_cert = issue("unknown", unknown_key, unknown_ca, "localhost", "DNS:localhost")
cn_only_cert = issue("cn-only", trusted_key, trusted_ca, "localhost")
issue("wildcard", trusted_key, trusted_ca, "ignored.example.test", "DNS:*.example.test")
issue("partial-wildcard", trusted_key, trusted_ca, "ignored.example.test", "DNS:w*.example.test")
issue("broad-wildcard", trusted_key, trusted_ca, "ignored.test", "DNS:*.test")
issue("ip-as-dns", trusted_key, trusted_ca, "127.0.0.1", "DNS:127.0.0.1")
issue("cn-ip", trusted_key, trusted_ca, "127.0.0.1")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        if self.server.tls_context is not None:
            self.request = self.server.tls_context.wrap_socket(self.request, server_side=True)
        super().setup()

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except ssl.SSLError:
            self.close_connection = True

    def read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                size = int(self.rfile.readline().split(b";", 1)[0].strip(), 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks).decode("utf-8", errors="replace")
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length).decode("utf-8", errors="replace") if length else ""

    def serve(self):
        body = self.read_body()
        log_event({
            "type": "request",
            "server": self.server.server_label,
            "method": self.command,
            "path": self.path,
            "body": body,
        })
        payload = json.dumps({
            "server": self.server.server_label,
            "method": self.command,
            "path": self.path,
            "body": body,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Test-Server", self.server.server_label)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    do_GET = serve
    do_POST = serve

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        log_event({
            "type": "server-error",
            "server": self.server_label,
            "error": traceback.format_exc(),
        })


servers = []
ready = {"directory": str(root), "ports": {}}
for label, cert in (
    ("good", good_cert),
    ("wrong", wrong_cert),
    ("unknown", unknown_cert),
    ("cn-only", cn_only_cert),
    ("http", None),
):
    server = Server(("127.0.0.1", 0), Handler)
    server.server_label = label
    server.tls_context = None
    if cert is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert, keyfile=leaf_key)

        def record_sni(ssl_object, server_name, callback_context, label=label):
            log_event({"type": "sni", "server": label, "name": server_name})

        context.set_servername_callback(record_sni)
        server.tls_context = context
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    servers.append(server)
    ready["ports"][label] = server.server_address[1]

ready["cafile"] = str(trusted_ca)
ready["unknown_cafile"] = str(unknown_ca)
temporary_ready = root / "ready.json.tmp"
temporary_ready.write_text(json.dumps(ready), encoding="utf-8")
temporary_ready.replace(root / "ready.json")

try:
    while True:
        time.sleep(3600)
except KeyboardInterrupt:
    pass
finally:
    for server in servers:
        server.shutdown()
        server.server_close()
