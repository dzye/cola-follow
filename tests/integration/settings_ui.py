"""Exercise login and settings with an isolated server, disposable credentials and no NAS.
Run with PYTHONPATH=. python tests/integration/settings_ui.py [output-folder] [widths...].
"""
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from app.server import Application, ColaServer, Handler
from app.state import Store
from cleanup_ui import Downloads, Site


def check(browser, width, output):
    mobile = width <= 800
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ADMIN_PASSWORD="", COLA_BROWSE_ROOT="",
                                                          COLA_MEDIA_ROOT="", COLA_QB_ROOT=""):
        root = Path(tmp).resolve()
        store = Store(root / "state")
        config = {"api_key": "offline", "qb_url": Downloads.base, "save_path": "/downloads",
                  "interval": 15, "qb_user": "", "qb_pass": ""}
        store.add_directory("常用", "/downloads/电视剧")
        presets = store.directories()
        qb = Downloads(root)
        qb.login = lambda: None
        app = Application(store, "only-for-tests", Site, lambda _: qb)
        app.agent_token_action({"action": "create", "name": "同名测试"})
        older_id = store.agent_tokens()[0]["id"]
        server = ColaServer(("127.0.0.1", 0), Handler)
        server.application = app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page = browser.new_page(viewport={"width": width, "height": 844 if mobile else 930},
                                is_mobile=mobile, has_touch=mobile, locale="zh-CN")
        page.set_default_timeout(8500)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        loc = page.locator
        key = loc("#settings-form [name=api_key] input")
        qb_password = loc("#settings-form [name=qb_pass] input")
        interval = loc("#settings-form [name=interval] input")
        path = loc("#settings-form [name=save_path] input")
        password = loc("#password-form [name=current_password] input")
        preset = loc("#directory-form [name=path] input")
        token = loc("#agent-token-value")
        rows = loc("#agent-token-list .directory-item")

        def tap(selector):
            target = loc(selector)
            target.tap() if mobile else target.click()

        def login(view="home", value="only-for-tests"):
            loc("#password input").fill(value)
            tap("#login-form wa-button")
            expect(loc("#" + view)).to_be_visible()

        def navigate(button):
            if mobile:
                tap("#nav-toggle")
                expect(loc("#nav-toggle")).to_have_attribute("aria-expanded", "true")
                expect(loc(".workspace")).to_have_js_property("inert", True)
            tap("#logout" if button == "logout" else "#nav-" + button)
            expect(loc("#login" if button == "logout" else "#" + button)).to_be_visible()
            if mobile:
                expect(loc("#nav-toggle")).to_have_attribute("aria-expanded", "false")
                expect(loc(".workspace")).to_have_js_property("inert", False)

        def screenshot(label):
            if output:
                page.wait_for_timeout(320 if mobile else 100)
                page.screenshot(path=output / f"{width}-{label}.png", animations="disabled", full_page=True,
                                mask=[token, password, loc("#password")] if label == "failure" else [])

        def active_tab(name):
            tab = loc("#tab-" + name)
            expect(tab.get_by_role("tab")).to_have_attribute("aria-selected", "true")
            expect(loc(".settings-tabs [aria-selected=true]:visible")).to_have_count(1)
            expect(loc('[role="tabpanel"]:visible')).to_have_count(1)
            expect(loc("#" + tab.get_attribute("aria-controls"))).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for item in loc(".settings-tabs wa-button:visible").all():
                assert item.bounding_box()["height"] >= 44

        def revoke_last(expected_id):
            tap("#agent-token-list .directory-item:last-child wa-button")
            with page.expect_response("**/api/agent-token") as response:
                tap("#confirm-accept")
            assert response.value.request.post_data_json == {"action": "revoke", "id": expected_id}
            expect(rows).to_have_count(len(store.agent_tokens()))

        def folder_help(button):
            tap(button)
            expect(loc("#folder-setup")).to_be_visible()
            tap("#folder-cancel")
            expect(loc("#folder-dialog dialog[open]")).to_have_count(0)

        try:
            page.goto(f"http://127.0.0.1:{server.server_port}", wait_until="networkidle")
            login("settings")
            # Restoring the session skips the form resets done by the login screen.
            page.reload(wait_until="networkidle")
            active_tab("connection")
            tap("#save-settings")
            expect(key).to_be_focused()
            assert not store.config()
            key.fill(config["api_key"])
            loc("#settings-form [name=qb_url] input").fill(config["qb_url"])
            path.fill(config["save_path"])
            tap("#save-settings")
            expect(loc("#home")).to_be_visible()
            assert store.config() == config
            page.reload(wait_until="networkidle")
            expect(loc("#home")).to_be_visible()
            navigate("settings")
            expect(key).to_have_value("")
            tap("#save-settings")
            expect(loc("#home")).to_be_visible()
            assert store.config() == config

            page.reload(wait_until="networkidle")
            expect(loc("#home")).to_be_visible()
            if mobile:
                tap("#nav-toggle")
                expect(loc("#main-nav")).to_be_visible()
                page.keyboard.press("Escape")
                expect(loc("#main-nav")).to_be_hidden()
                expect(loc(".workspace")).to_have_js_property("inert", False)

            navigate("settings")
            active_tab("connection")
            expect(loc("#password-form")).to_be_hidden()
            expect(loc("#agent-panel")).to_be_hidden()
            screenshot("connection")
            folder_help("#browse-default")
            if not mobile:
                loc("#tab-connection").focus()
                for keypress, tab in [("ArrowLeft", "agent"), ("ArrowRight", "connection"),
                                      ("End", "agent"), ("Home", "connection")]:
                    page.keyboard.press(keypress)
                    active_tab(tab)
                    expect(loc("#tab-" + tab)).to_be_focused()
                page.keyboard.press("Tab")
                expect(loc("#settings-form [name=api_key] input")).to_be_focused()
            interval.fill("37")
            path.fill("/downloads/未提交")
            navigate("settings")
            expect(interval).to_have_value("37")
            navigate("parameters")
            active_tab("directories")
            folder_help("#browse-preset")
            tap("#directory-submit")
            name = loc("#directory-form [name=name] input")
            expect(name).to_be_focused()
            name.fill("新目录")
            preset.fill("/downloads/新目录")
            tap("#directory-submit")
            row = loc("#directory-list .directory-item").filter(has_text="新目录")
            expect(row).to_be_visible()
            tap('#directory-list .directory-item:has-text("新目录") wa-button:has-text("编辑")')
            preset.fill("/downloads/已修改")
            tap("#directory-submit")
            expect(row).to_contain_text("/downloads/已修改")
            tap('#directory-list .directory-item:has-text("新目录") wa-button:has-text("删除")')
            tap("#confirm-accept")
            expect(row).to_have_count(0)
            assert store.directories() == presets
            tap('#directory-list wa-button:has-text("编辑")')
            expect(preset).to_have_value(presets[0]["path"])
            preset.fill("/downloads/草稿")
            tap("#tab-folder-start")
            active_tab("folder-start")
            folder_help("#folder-start-edit")
            tap("#tab-directories")
            active_tab("directories")
            expect(preset).to_have_value("/downloads/草稿")
            navigate("settings")
            expect(interval).to_have_value("37")
            expect(path).to_have_value("/downloads/未提交")
            screenshot("settings")

            tap("#tab-password")
            active_tab("password")
            screenshot("password")
            tap("#password-form wa-button")
            expect(password).to_be_focused()
            password.fill("unsubmitted-value")

            # Token labels can repeat. Revoking the older token must leave the new one available.
            tap("#tab-agent")
            active_tab("agent")
            screenshot("agent")
            tap("#agent-audit-toggle")
            expect(loc("#agent-audit-list")).to_be_visible()
            tap("#agent-audit-toggle")
            expect(loc("#agent-audit-list")).to_be_hidden()
            tap("#agent-token-submit")
            expect(loc("#agent-token-form [name=name] input")).to_be_focused()
            loc("#agent-token-form [name=name] input").fill("同名测试")
            tap("#agent-token-submit")
            expect(rows).to_have_count(2)
            newer_id = store.agent_tokens()[0]["id"]
            assert newer_id != older_id
            expect(loc("#agent-token-once")).to_be_visible()
            revoke_last(older_id)
            expect(loc("#agent-token-once")).to_be_visible()
            token_hash = app.token_hash(token.evaluate("el => el.value"))
            assert store.authenticate_agent(token_hash) == newer_id
            revoke_last(newer_id)
            assert store.authenticate_agent(token_hash) is None
            expect(loc("#agent-token-once")).to_be_hidden()
            expect(token).to_have_js_property("value", "")

            tap("#tab-connection")
            active_tab("connection")
            expect(interval).to_have_value("37")
            expect(path).to_have_value("/downloads/未提交")
            key.fill("unsaved-test-key")
            qb_password.fill("unsaved-test-pass")
            tap("#tab-password")
            expect(password).to_have_value("unsubmitted-value")
            navigate("parameters")
            tap("#tab-folder-start")
            navigate("logout")
            for field in (key, qb_password, password):
                expect(field).to_have_value("")
            login()
            navigate("settings")
            active_tab("connection")
            expect(password).to_have_value("")
            expect(interval).to_have_value("15")
            expect(path).to_have_value(config["save_path"])
            navigate("parameters")
            active_tab("directories")
            expect(loc("#directory-cancel")).to_be_hidden()
            expect(loc("#directory-form-title")).to_have_text("添加目录")
            expect(preset).to_have_value("")
            assert store.config() == config and store.directories() == presets

            # Finishing a slow save must not pull the user off another page.
            navigate("settings")
            interval.fill("39")
            delayed = []
            page.route("**/api/settings", lambda route: delayed.append(route), times=1)
            with page.expect_request("**/api/settings"):
                tap("#save-settings")
            expect(loc("#save-settings")).to_have_js_property("disabled", True)
            navigate("parameters")
            with page.expect_response("**/api/dashboard"):
                delayed[0].continue_()
            expect(loc("#save-settings")).to_have_js_property("disabled", False)
            expect(loc("#parameters")).to_be_visible()
            navigate("settings")
            expect(interval).to_have_value("39")
            assert store.config()["interval"] == 39 and store.config()["api_key"] == "offline"
            interval.fill("40")
            tap("#save-settings")
            expect(loc("#home")).to_be_visible()
            expect(loc("#schedule")).to_contain_text("40 分钟")
            assert store.config()["interval"] == 40

            page.reload(wait_until="networkidle")
            navigate("settings")
            tap("#tab-password")
            password.fill("only-for-tests")
            replacement = "changed-for-tests"
            for field in ("new_password", "confirm_password"):
                loc(f"#password-form [name={field}] input").fill(replacement)
            tap("#password-form wa-button")
            expect(loc("#password-msg")).to_contain_text("管理密码已更新")
            expect(password).to_have_value("")
            page.reload(wait_until="networkidle")
            expect(loc("#home")).to_be_visible()
            navigate("logout")
            login(value=replacement)
            assert not errors, errors
            print(width, "PASS", flush=True)
        except Exception:
            screenshot("failure")
            print(width, errors, flush=True)
            raise
        finally:
            page.context.close()
            server.shutdown()
            server.server_close()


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
