"""Exercise the WXPush settings with temporary Cola and fake WXPush servers on loopback.
Run with PYTHONPATH=. python tests/integration/notifications_ui.py [output-folder] [widths...].
"""
import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from app.server import Application, ColaServer, Handler
from app.state import Store


class FakeWXPush(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        token = self.headers.get("Authorization")
        self.server.calls.append((self.path, token, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        accepted = token == "Bearer temporary"
        self.send_response(200 if accepted else 401)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        message = "Successfully sent messages to 1 user(s). First response: ok" if accepted else "Invalid token"
        self.wfile.write(json.dumps({"msg": message}).encode())


def check(browser, width, output):
    mobile = width <= 800
    with tempfile.TemporaryDirectory() as tmp, ColaServer(("127.0.0.1", 0), Handler) as server, \
            HTTPServer(("127.0.0.1", 0), FakeWXPush) as wx:
        store = Store(Path(tmp))
        server.application = Application(store, "only-for-tests")
        wx.calls = []
        threading.Thread(target=wx.serve_forever, daemon=True).start()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN")
        page.set_default_timeout(7500)
        loc = page.locator
        errors, requests = [], []
        events = ["complete", "stalled", "replacement_failed", "site_error", "qb_error"]
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        def track(request):
            if "/api/notifications" in request.url:
                requests.append((request.url.split("/")[-1], request.post_data_json))

        def tap(selector):
            loc(selector).tap() if mobile else loc(selector).click()

        def picture(label):
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for item in loc("#settings :is(wa-button, wa-checkbox):visible").all():
                assert item.bounding_box()["height"] >= 44
            if output:
                page.evaluate("window.scrollTo(0, 0)")
                page.screenshot(path=output / f"{width}-{label}.png", animations="disabled", full_page=True)

        page.on("request", track)
        token = loc("#notifications-token input")
        address = loc("#notifications-url input")
        message = loc("#notifications-msg")
        history = loc("#notifications-history")
        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            loc("#password input").fill("only-for-tests")
            tap("#login-form wa-button")
            expect(loc("#settings-form")).to_be_visible()
            assert not requests
            if mobile:
                tap("#tab-notifications")
            else:
                loc("#tab-connection").focus()
                page.keyboard.press("ArrowRight")
                expect(loc("#tab-notifications")).to_be_focused()
            expect(history).to_contain_text("还没有通知记录")
            expect(loc("#notifications-token")).to_have_attribute("type", "password")
            picture("initial")

            url = f"http://127.0.0.1:{wx.server_port}"
            address.fill(url)
            token.fill("invalid")
            tap("#notifications-test")
            expect(message).to_contain_text("拒绝访问")
            expect(history).to_contain_text("失败")
            token.fill("temporary")
            tap("#notifications-test")
            expect(message).to_contain_text("已受理")
            expect(history).to_contain_text("已受理")
            assert requests[-2] == ("test", dict(enabled=False, url=url, token="temporary",
                                                   events=events, hide_title=False))
            assert not server.application.notifications.action("notifications", {})["url"]
            assert wx.calls[-1][:2] == ("/wxsend", "Bearer temporary")
            assert set(wx.calls[-1][2]) == {"title", "content"}
            tap("#notifications-enabled")
            tap(".notification-events wa-checkbox[value=sent]")
            tap(".notification-events wa-checkbox[value=stalled]")
            tap("#notifications-hide-title")
            tap("#tab-password")
            tap("#tab-notifications")
            expect(token).to_have_value("temporary")
            tap("#notifications-save")
            expect(message).to_contain_text("已保存")
            expect(token).to_have_value("")
            expect(loc("#notifications-token")).to_have_js_property("placeholder", "已保存，留空沿用")
            assert requests[-2] == ("save", dict(enabled=True, url=url, token="temporary", hide_title=True,
                                                   events=["sent", "complete", *events[2:]]))
            stored = server.application.notifications.action("notifications", {})
            assert stored["enabled"] and stored["hide_title"] and stored["has_token"]
            assert stored["events"] == ["sent", "complete", *events[2:]] and "token" not in stored
            store.write("""INSERT INTO notification_outbox(time,topic,title,content,status,message)
                           VALUES(1716690120,'check',?,'','等待重试','连接超时')""",
                        ("长剧名" * 10 + " <img src=x> 第 3 集下载完成",))
            tap("#notifications-refresh")
            expect(history).to_contain_text("等待重试")
            expect(history.locator("img")).to_have_count(0)
            picture("saved")

            address.fill(url + "/wxsend")
            tap("#notifications-test")
            expect(message).to_contain_text("已受理")
            expect(loc("#notifications-test")).to_have_js_property("disabled", False)
            assert requests[-2][0] == "test" and requests[-2][1]["token"] == ""
            assert len(wx.calls) == 3 and wx.calls[-1][:2] == ("/wxsend", "Bearer temporary")
            token.fill("old-draft")
            address.fill(f"http://127.0.0.1:{server.server_port}")
            expect(token).to_have_value("")
            count = len(requests)
            tap("#notifications-test")
            expect(message).to_contain_text("重新填写 API Token")
            assert len(requests) == count
            token.fill("new-draft")
            if mobile:
                tap("#nav-toggle")
            tap("#logout")
            expect(loc("#login")).to_be_visible()
            expect(token).to_have_value("")
            expect(address).to_have_value("")
            expect(history).to_be_empty()
            assert not errors, errors
            print(width, "PASS", flush=True)
        finally:
            page.context.close()
            server.shutdown()
            wx.shutdown()


if __name__ == "__main__":
    out = Path(sys.argv[1]) if sys.argv[1:] else None
    if out:
        out.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as p:
        chrome = p.chromium.launch(channel="chrome", headless=True)
        try:
            for w in map(int, sys.argv[2:] or [1440, 390, 320]):
                check(chrome, w, out)
        finally:
            chrome.close()
