"""Single-device receiver. Only the two public keys cross the provisioning channel."""
import json
import os
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.exceptions import InvalidTag

from checkin.bridge import Ledger, require


def channel(folder, peer):
    path = folder / "nas.key"
    if not path.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        with path.open("xb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    key = serialization.load_pem_private_key(path.read_bytes(), None)
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.CompressedPoint)
    (folder / ("peer-" + public.hex())).touch()
    other = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes.fromhex(peer.read_text().strip()))
    shared = key.exchange(ec.ECDH(), other)
    keys = HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=b"cola-attendance-v1").derive(shared)
    return AESGCM(keys[:32]), AESGCM(keys[32:])


class Receiver(BaseHTTPRequestHandler):
    timeout = 4

    def log_message(self, *args):
        pass

    def reply(self, code, data=b""):
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(204 if self.path == "/healthz" else 404)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", "-1"))
            require(self.path == "/v1" and 28 < size <= 32768)
            require(self.headers.get_content_type() == "application/octet-stream")
            data = self.rfile.read(size)
            nonce = data[:12]
            plain = self.server.inbound.decrypt(nonce, data[12:], b"checkin")
            msg = json.loads(plain)
            require(type(msg) is dict and type(msg.get("ts")) is int and abs(msg.pop("ts") - time.time()) < 90)
            result = getattr(self.server,'scheduler',self.server.ledger).dispatch(msg, nonce)
            iv = os.urandom(12)
            response = iv + self.server.outbound.encrypt(iv, json.dumps(result).encode(), nonce)
        except (ValueError, InvalidTag, TypeError, OverflowError, RecursionError):
            self.reply(403)
            return
        self.reply(200, response)


def main():
    os.umask(0o077)
    root = Path(os.getenv("CHECKIN_DATA", "/report"))
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    server = HTTPServer((os.getenv("CHECKIN_BIND", "0.0.0.0"), 8799), Receiver)
    server.inbound, server.outbound = channel(root, Path(os.getenv("CHECKIN_PEER", "/probe/client.pub")))
    server.ledger = Ledger(root)
    from checkin.nas import Scheduler
    server.scheduler = Scheduler(root,server.ledger)
    threading.Thread(target=server.scheduler.loop,daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
