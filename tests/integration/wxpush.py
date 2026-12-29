"""Offline Cola → upstream WXPush → simulated WeChat API.

Run `python3 tests/integration/wxpush.py` after pulling the two images below.
Both containers share a loopback-only namespace. No live configuration, ports,
credentials, outbound connections or existing data volumes are required.
"""
import socket
import subprocess
import sys
import time
from pathlib import Path

WXPUSH = "ghcr.io/frankiejun/wxpush@sha256:287f7328f6da9b64d54988dc6356feece8d07d9c7cac52cc2f2d3ad5641a22ba"
COLA = "mikey9302/cola-follow:1.12.0"


def check():
    from app.clients import Problem
    from app.notifications import send_wxpush

    deadline = time.monotonic() + 8
    while True:
        try:
            with socket.create_connection(("127.0.0.1", 3939), timeout=1):
                break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)

    url = "http://127.0.0.1:3939"
    token = "fake-api-token-for-testing"
    title = "可乐追剧 · 测试"
    content = "《测试 & 演示》S01E03\n下载完成 100%"
    assert send_wxpush(url, token, title, content) is None
    for key, message in [("invalid-test-token", content), (token, "拒收")]:
        try:
            send_wxpush(url, key, title, message)
        except Problem as exc:
            assert key not in str(exc) and "fake-private-detail" not in str(exc)
        else:
            raise AssertionError("WXPush rejection was treated as success")


def run():
    script = Path(__file__).resolve()
    mock = script.with_name("wxpush_mock.mjs")
    app = script.parents[2] / "app"
    container = subprocess.check_output([
        "docker", "run", "--pull=never", "--network=none", "--rm", "-d",
        "-v", f"{mock}:/mock.mjs:ro", "-e", "WX_APPID=fake-app", "-e", "WX_SECRET=fake-secret",
        "-e", "WX_USERID=fake-user", "-e", "WX_TEMPLATE_ID=fake-template",
        "-e", "API_TOKEN=fake-api-token-for-testing", "--entrypoint", "node",
        WXPUSH, "--import=/mock.mjs", "/app/runtime/server.mjs"
    ], text=True).strip()
    try:
        subprocess.run([
            "docker", "run", "--pull=never", f"--network=container:{container}", "--rm",
            "-v", f"{app}:/opt/cola/app:ro", "-v", f"{script}:/opt/cola/check.py:ro",
            "--entrypoint", "python", COLA, "-B", "/opt/cola/check.py", "--inside"
        ], check=True)
        # A bad API token must not reach either WeChat endpoint.
        calls = subprocess.check_output(["docker", "logs", container], text=True).splitlines()
        assert calls == ["token", "template", "token", "rejected"], calls
        print("PASS: WXPush delivery, invalid API token and mocked WeChat rejection")
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    if sys.argv[1:] == ["--inside"]:
        check()
    else:
        run()
