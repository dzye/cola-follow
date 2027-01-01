"""xvfb-run -a python -m checkin.tests.extension_e2e (isolated Linux Chromium)."""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


def serve(root):
    # This subprocess uses Debian's python3-cryptography. No existing keys are used.
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from checkin.bridge_server import HTTPServer, Receiver, Ledger, channel

    os.umask(0o077)
    client = ec.generate_private_key(ec.SECP256R1())
    peer = root / "client.pub"
    peer.write_text(client.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.CompressedPoint).hex())
    server = HTTPServer(("127.0.0.1", 0), Receiver)
    server.inbound, server.outbound = channel(root, peer)
    server.ledger = Ledger(root)
    from checkin.nas import Scheduler
    server.scheduler=Scheduler(root,server.ledger)
    point = bytes.fromhex(next(root.glob("peer-*")).name[5:])
    other = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    key = HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=b"cola-attendance-v1").derive(
        client.exchange(ec.ECDH(), other))
    endpoint = "http://127.0.0.1:" + str(server.server_port)
    (root / "ext" / "pair.json").write_text(json.dumps({
        "endpoint": endpoint, "inbound": base64.b64encode(key[:32]).decode(),
        "outbound": base64.b64encode(key[32:]).decode()}))
    print(endpoint, flush=True)
    server.serve_forever()


def luna_picture():
    # Synthetic PNG with a tinted background, scattered noise and six glyphs.
    import zlib
    from struct import pack
    def chunk(name, data):
        return pack(">I", len(data)) + name + data + pack(">I", zlib.crc32(name + data))
    rows = [bytearray([210]*150) for _ in range(40)]
    for k, bits in enumerate(("3c66c3c3c3c3dbcf663d", "060e1e3666c6ff060606", "ff181818181818181818",
                              "1838781818181818187e", "7ec3c0c07e030303c37e", "3c66c3663c66c3c3663c")):
        for y, mask in enumerate(bytes.fromhex(bits)):
            for x in range(8):
                if mask & (128 >> x):
                    rows[15+y][24+k*18+x] = 9
        rows[13][23+k*18] = 20
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', pack('>IIBBBBB',150,40,8,0,0,0,0))
            + chunk(b'IDAT',zlib.compress(b''.join(b'\0'+row for row in rows))) + chunk(b'IEND', b''))


def exercise(context, endpoint, ext):
    blocked=[]
    def route_request(route):
        req=route.request
        if req.url.startswith("chrome-extension://") or req.url==endpoint+"/v1":
            return route.continue_()
        blocked.append('unexpected')
        return route.abort()

    context.route("**/*",route_request)
    worker=context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker",timeout=12000)
    report=context.new_page()
    report.goto(worker.url.replace("worker.js","report.html"),wait_until="networkidle")
    report.locator("#results li").first.wait_for(timeout=6000)
    assert report.locator("#results li").count()==len(json.loads((ext / "stations.json").read_text()))
    for width in (1280,390,320):
        report.set_viewport_size(dict(width=width,height=920))
        assert report.evaluate('document.documentElement.scrollWidth<=innerWidth')
    context.add_cookies([
        dict(name="c_secure_uid",value="fixture",domain=domain,httpOnly=True,secure=secure,path="/")
        for domain, secure in [("www.lunacd.cc",True),(".btschool.club",False),("carpt.net",False)]
    ])
    for label in ("BTSCHOOL","CarPT"):
        report.locator('#results li').filter(has_text=label).locator("wa-checkbox").click()
    row=report.locator('#results li').filter(has_text="LunaCD")
    row.locator("wa-checkbox").click()
    report.locator("#save").click()
    row.filter(has_text="已同步").wait_for(timeout=7000)
    for label in ("BTSCHOOL","CarPT"):
        report.locator('#results li').filter(has_text=label).filter(has_text="已同步").wait_for(timeout=7000)
    assert not worker.evaluate("chrome.alarms.get('cola-daily')")
    assert worker.evaluate("chrome.alarms.get('cola-login-sync')")['periodInMinutes']==360
    assert not blocked
    print('PASS paired login sync. No local site requests, no desktop sign-in',flush=True)
    report.reload(wait_until='networkidle')
    row.filter(has_text="已同步").wait_for(timeout=7000)
    row.locator("wa-checkbox").click()
    report.locator("#save").click()
    row.filter(has_text="未同步").wait_for(timeout=7000)
    assert not blocked


def run(source):
    from playwright.sync_api import sync_playwright

    with TemporaryDirectory() as temp:
        root = Path(temp)
        ext = root / "ext"
        ext.mkdir()
        subprocess.run(["node", "checkin/assets.cjs", temp + "/ext"], check=True)
        for name in ("schedule.js", "worker.js", "transport.js", "stations.json", "report.html", "report.css", "report.js"):
            shutil.copyfile(source / name, ext / name)
        manifest = json.loads((source / "manifest.json").read_text())
        # Keep the production cookie permissions. All actual site requests are blocked above.
        manifest["host_permissions"].append("http://127.0.0.1/*")
        (ext / "manifest.json").write_text(json.dumps(manifest))
        child = subprocess.Popen([sys.executable, "-B", "-m", "checkin.tests.extension_e2e", "--serve", temp],
                                 stdout=subprocess.PIPE, text=True)
        try:
            endpoint = child.stdout.readline().strip()
            assert endpoint.startswith("http://127.0.0.1:"), "receiver"
            with sync_playwright() as pw:
                ctx = pw.chromium.launch_persistent_context(
                    str(root / "profile"), channel="chromium", headless=True,
                    executable_path=os.environ.get("CHECKIN_BROWSER"),
                    args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                          "--disable-background-networking", "--no-proxy-server", "--disable-quic",
                          "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"])
                try:
                    exercise(ctx, endpoint, ext)
                finally:
                    ctx.close()
        finally:
            child.terminate()
            child.wait(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--extension", type=Path, default=Path(__file__).resolve().parents[1] / "chrome")
    parser.add_argument("--serve", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.serve:
            serve(args.serve)
        else:
            run(args.extension)
    except Exception as error:
        import traceback
        traceback.print_tb(error.__traceback__, limit=5)
        reason = re.sub(r"[^a-zA-Z0-9_-]", "-", str(error).split("\n")[0][:94])
        print("FAIL", type(error).__name__, reason,
              file=sys.stderr)
        sys.exit(1)
