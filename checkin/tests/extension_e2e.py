"""xvfb-run -a python -m checkin.tests.extension_e2e (isolated Linux Chromium)."""
import argparse
import base64
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urljoin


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


def exercise(context, endpoint):
    from checkin.tests.browser_fixture import AMOUNTS, NEXUS, homepage, retro_page
    from checkin.probe import SITES

    homes = {data[0]: site for site, data in SITES.items()}
    calendar = urljoin(SITES["retrotoon"][0], "/attendance.php")
    actions = {urljoin(SITES[s][0], "/attendance.php" if s in NEXUS else "/fixture")
               : s for s in (*NEXUS, "colapt", "bitporn")}
    counts = Counter()
    blocked = []
    stale = False

    def route_request(route):
        req = route.request
        url = req.url
        if url.startswith("chrome-extension://") or (url == endpoint + "/v1" and req.method == "POST"):
            return route.continue_()
        if req.resource_type != "document":
            blocked.append("subresource")
            return route.abort()
        if req.method == "GET" and url in homes:
            site = homes[url]
            html = homepage(site, bool(counts[site]) and not stale)
            if site in ("colapt", "bitporn"):
                html = html.replace("console.log('fixture-claim')", "location.assign('/fixture')")
        elif req.method == "GET" and url in actions:
            counts[actions[url]] += 1
            html = "ok"
        elif url == calendar and req.method == "POST":
            counts["retrotoon"] += 1
            html = "<script>location.replace('/attendance.php?claimed=1')</script>"
        elif url == calendar and req.method == "GET":
            html = retro_page(bool(counts["retrotoon"]) and not stale)
        elif url == calendar + "?claimed=1" and req.method == "GET":
            html = retro_page(done=True, receipt=True)
        else:
            blocked.append("document")
            return route.abort()
        route.fulfill(content_type="text/html; charset=utf-8",
                      body='<!doctype html><link rel="icon" href="data:,">' + html)

    context.route("**/*", route_request)
    workers = context.service_workers
    worker = workers[0] if workers else context.wait_for_event("serviceworker", timeout=12000)
    assert worker.url.startswith("chrome-extension://") and worker.url.endswith("/worker.js"), "worker"
    # Chromium can report the service worker before the initial importScripts finishes.
    for _ in range(40):
        if worker.evaluate("typeof run === 'function' && typeof phase === 'string'"):
            break
        context.pages[0].wait_for_timeout(150)
    else:
        raise AssertionError("startup")
    # A new tab's first request can precede Playwright's route installation. Stage
    # only the synthetic site tabs at about:blank so they cannot escape interception.
    # The installed extension, its injected DOM logic and receiver stay unchanged.
    worker.evaluate("""() => {
        const create = chrome.tabs.create.bind(chrome.tabs);
        chrome.tabs.create = async options => {
            if (!Object.values(pages).includes(options.url)) return create(options);
            const tab = await create({...options, url:'about:blank'});
            await pause(600);
            return chrome.tabs.update(tab.id, {url:options.url});
        };
    }""")
    report = context.new_page()
    report.on("pageerror", lambda exc: print("pageerror", str(exc)[:165], flush=True))
    report.goto(worker.url.replace("worker.js", "report.html"), wait_until="networkidle")
    report.locator("#results li").first.wait_for(timeout=5000)
    assert report.locator("#results li").count() == 8
    assert report.locator("#manual").evaluate("el=>el.disabled")
    assert not worker.evaluate("chrome.alarms.get('cola-daily')")
    report.locator("#audit").click()
    report.locator("#phase").filter(has_text="本轮结束").wait_for(timeout=55000)
    assert not counts and not blocked, "audit must not submit"
    assert report.locator('#results li[data-result="warn"]').count() == 7
    assert report.locator('#results li[data-result="good"]').count() == 1
    print("PASS audit only, zero requests to claim",flush=True)
    for width in (1280, 390, 320):
        report.set_viewport_size(dict(width=width, height=920))
        assert report.evaluate('document.documentElement.scrollWidth<=innerWidth'), width
    for item in report.locator("#results li").all():
        item.locator("wa-checkbox").click()
        item.locator("wa-input input").fill("00:00")
    report.locator("#save").click()
    report.get_by_text("计划已保存。").wait_for(timeout=4000)
    report.reload(wait_until="networkidle")
    assert worker.evaluate("chrome.alarms.get('cola-daily')")["periodInMinutes"] == 1
    assert worker.evaluate("readPlan().then(p=>Object.values(p).every(r=>r.enabled && r.time==='00:00'))")
    print("PASS settings, alarm, persistence, desktop and mobile", flush=True)
    for outcome in ("confirmed", "claimed", "locked"):
        # Third pass serves stale offers to exercise the persisted submission guard.
        stale = outcome == "locked"
        phase, failed, observations = worker.evaluate(
            "async mode => { await run(mode); return [phase, failed, observations] }",
            "auto" if outcome == "confirmed" else "manual")
        print(outcome, phase, failed, {s: r.get("status") for s, r in observations.items()}, flush=True)
        assert phase == "finished" and not failed, "worker-" + phase + "-" + "-".join(failed)
        # The preceding audit already visited DigitalCore. No second visit is due.
        if outcome == "confirmed":
            assert "digitalcore" not in observations
            observations["digitalcore"] = worker.evaluate("historyRows().then(h=>h.digitalcore)")
        assert not blocked and set(observations) == set(AMOUNTS), "routing-" + "-".join(blocked[:3])
        for site in AMOUNTS:
            assert counts[site] == int(site != "digitalcore"), "count-" + site + "-" + observations[site]["status"]
        for site, amount in AMOUNTS.items():
            row = observations[site]
            if site == "digitalcore":
                assert row["status"] == "visit" and row["streak"] == 3 and "amount" not in row, site
            else:
                assert row["status"] == outcome, site + "-" + outcome
                if outcome == "confirmed":
                    assert row["amount"] == amount, site + "-amount"
        report.reload(wait_until="networkidle")
        report.locator("#phase").filter(has_text="本轮结束").wait_for(timeout=6000)
        assert report.locator('#results li[data-result="good"]').count() == (1 if stale else 8), "report-state"
        assert not worker.evaluate("async()=>due(await readPlan(),await historyRows(),chinaTime())")
        print(outcome, "OK", flush=True)


def run(source):
    from playwright.sync_api import sync_playwright

    with TemporaryDirectory() as temp:
        root = Path(temp)
        ext = root / "ext"
        ext.mkdir()
        subprocess.run(["node", "checkin/assets.cjs", temp + "/ext"], check=True)
        for name in ("schedule.js", "worker.js", "transport.js", "weekly.js", "sites.js", "report.html", "report.css", "report.js"):
            shutil.copyfile(source / name, ext / name)
        manifest = json.loads((source / "manifest.json").read_text())
        manifest["host_permissions"] = [p for p in manifest["host_permissions"] if p.startswith("https://")]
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
                    exercise(ctx, endpoint)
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
