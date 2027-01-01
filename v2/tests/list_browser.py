"""Exercise each shell route against a disposable server, without external requests."""

import json
import os
import secrets
import sys
from pathlib import Path

root = Path(os.environ["COLA_TEST_DIR"]).resolve()
data = root / "isolated"
port = 18829
url = f"http://127.0.0.1:{port}"
if sys.argv[1:] == ["serve"]:
    import uvicorn
    from test_seed_issues import SeedIssues

    from cola2.api import build
    from cola2.connectors import Hub

    assert not data.exists()
    seed = SeedIssues()
    seed.setUp()
    audit = root / "audit.json"
    audit.write_text(json.dumps(dict(snapshot=seed.snap, accounts=[seed.row])))
    audit.chmod(0o600)
    os.environ["COLA2_SEED_AUDIT_FILE"] = str(audit)
    uvicorn.run(build(data, hub=Hub()), host="127.0.0.1", port=port, access_log=False)
    raise SystemExit

from playwright.sync_api import expect, sync_playwright  # noqa: E402

paths = [
    "home",
    "search",
    "subscriptions",
    "records",
    "tasks/me",
    "tasks/system",
    "account",
    "metadata",
    "subtitles",
    "notifications",
    "cleanup",
    "watches",
    "admin/sites",
    "admin/users",
    "admin/connections",
    "admin/notifications",
    "admin/refill",
    "admin/reclaim",
    "admin/seed-issues",
    "admin/scrape",
]
with sync_playwright() as pl:
    browser = pl.chromium.launch(
        headless=True, executable_path=os.environ.get("CHROMIUM_BIN")
    )
    pg = browser.new_page()
    pg.set_default_timeout(5000)
    errors = []
    requests = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.on("request", lambda req: requests.append(req.url))
    pg.route(
        "**/*",
        lambda route: (
            route.continue_()
            if route.request.url.startswith(url + "/")
            else route.abort()
        ),
    )

    def click(text):
        pg.get_by_role("button", name=text, exact=True).first.click()

    def check_layout():
        problems = pg.evaluate("""() => {
            const problems = [];
            const box = el => el.getBoundingClientRect();
            for (const button of document.querySelectorAll('button')) {
                if (button.innerText === '重置' && !button.closest('.filter-actions'))
                    problems.push('筛选操作未分组');
            }
            for (const group of document.querySelectorAll('.pager, .filter-actions')) {
                if (!group.getClientRects().length) continue;
                const edge = group.closest('.tc-filters') || group.parentElement;
                const last = group.querySelector('.page-buttons button:last-child') || group.lastElementChild;
                if (Math.abs(box(last).right - box(edge).right) > 1)
                    problems.push('未靠右 ' + group.innerText);
                if (group.matches('.pager') && group.previousElementSibling &&
                    box(group).top - box(group.previousElementSibling).bottom < 16)
                    problems.push('分页间距不足 ' + group.innerText);
                for (const button of group.querySelectorAll('[data-slot="button"]')) {
                    if (innerWidth <= 880 && box(button).height < 44)
                        problems.push('触控高度不足 ' + button.innerText);
                }
            }
            const main = document.querySelector('main.content');
            if (main && innerWidth >= 768) {
                for(const form of main.querySelectorAll('form')) {
                    if(!form.getClientRects().length || form.closest('[role=dialog], .row, .person, .tc-row')) continue;
                    if(form.querySelectorAll('.field').length>=2 && box(form).width<box(main).width*.8)
                        problems.push("业务表单被限制在窄栏 " + form.innerText.slice(0,25));
                    for(const button of form.querySelectorAll('button[data-slot=button]')) {
                        if(box(button).width>box(main).width*.7) problems.push('整行按钮 '+button.innerText);
                    }
                }
                for(const grid of main.querySelectorAll('.settings-grid')) {
                    if(!grid.getClientRects().length || grid.children.length<2) continue;
                    if(Math.abs(box(grid.children[0]).top-box(grid.children[1]).top)>1)
                        problems.push('桌面字段未并排 '+grid.innerText);
                }
            }
            for(const bar of document.querySelectorAll('.settings-actions,.settings-bar')) {
                if(!bar.getClientRects().length) continue;
                const buttons=bar.querySelectorAll('button[data-slot=button]');
                if(buttons.length && Math.abs(box(buttons[buttons.length-1]).right-box(bar.parentElement).right)>1)
                    problems.push('设置操作未靠右 '+bar.innerText);
            }
            const browse = document.querySelector('.folder-field > .line > button:only-child');
            if (browse) {
                const folder = document.querySelector('.folder-field input');
                if (Math.abs(box(browse).top - box(folder).top)>1 ||
                    Math.abs(box(browse).height - box(folder).height)>1)
                    problems.push("浏览 NAS 与目录输入框未对齐");
            }
            const finder = document.querySelector('.finder');
            if (finder) {
                const query = box(finder.querySelector('[data-slot="search-input"]'));
                const sites = box(finder.querySelector('[data-slot="multi-select"]'));
                const select = box(finder.querySelector('.site-select button[data-slot="button"]'));
                if (Math.abs(query.top-sites.top)>1 || Math.abs(query.height-sites.height)>1 ||
                    Math.abs(query.height-select.height)>1 || sites.right >= select.left)
                    problems.push('搜索框和多选未对齐');
                if (box(finder.querySelector('.criteria')).bottom > query.top) problems.push('类型须在站点之前');
                if (innerWidth>800 && query.top !==
                    box(finder.querySelector('.filter-actions')).top)
                    problems.push('筛选按钮未与条件同行');
            }
            return problems;
        }""")
        assert not problems, (path, pg.viewport_size, problems)

    def check_widths(capture=None):
        for width in (1863, 1360, 1024, 768, 375):
            pg.set_viewport_size(dict(width=width, height=840))
            pg.wait_for_timeout(100)
            assert pg.locator("main").inner_text().strip(), path
            assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth"), (
                path,
                width,
            )
            check_layout()
            if capture and width in (375, 1360, 1863):
                pg.screenshot(path=root / f"{capture}{width}.png")

    path = "setup"
    try:
        pg.goto(url)
        password = secrets.token_urlsafe(20)
        for k, v in dict(
            code=(data / "setup-code").read_text().strip(),
            username="Owner",
            password=password,
            confirm=password,
        ).items():
            pg.locator(f'[name="{k}"]').fill(v)
        click("创建管理员")
        pg.get_by_text("返回登录").click()
        pg.locator('[name="username"]').fill("Owner")
        pg.locator('[name="password"]').fill(password)
        click("登录")
        pg.get_by_text("最近下载").wait_for()
        for path in paths:
            pg.goto(url + "/" + path, wait_until="networkidle")
            check_widths(path.replace("/", "-"))
            if path in (
                "subscriptions",
                "records",
                "watches",
                "cleanup",
                "admin/reclaim",
            ):
                resource = path if path.startswith("admin/") else "me/" + path
                endpoint = url + "/api/v2/" + resource + "*"
                pending = []
                pg.route(endpoint, lambda r: pending.append(r), times=1)
                empty = pg.locator("main .empty").first
                expect(empty).to_be_visible()
                before = empty.bounding_box()
                with pg.expect_request(endpoint):
                    click("刷新")
                expect(
                    pg.locator("main button[aria-busy=true] svg").first
                ).to_be_visible()
                assert empty.bounding_box() == before, path
                assert len(pending) == 1
                pending.pop().continue_()
                expect(pg.locator("main .empty").first).to_be_visible()
                expect(pg.locator("main [data-slot=spinner]:visible")).to_have_count(0)
            if path == "search":
                pages = []

                def search_results(route):
                    pages.append(route.request.post_data_json["page"])
                    response = route.fetch()
                    payload = response.json()
                    payload["sources"][0]["more"] = pages[-1] == 1
                    route.fulfill(response=response, json=payload)

                pg.route(url + "/api/v2/searches", search_results)
                pg.get_by_role("searchbox").fill("远岸")
                click("搜索")
                click("下一页")
                expect(pg.get_by_role("button", name="下一页")).to_be_disabled()
                check_widths("search-page2-")
                click("上一页")
                expect(pg.get_by_role("button", name="上一页")).to_be_disabled()
                assert pages == [1, 2]
                pg.unroute(url + "/api/v2/searches", search_results)

                def large_batch(route):
                    response = route.fetch()
                    data = response.json()
                    sample = data["items"][0]
                    data["items"] = [
                        dict(
                            sample,
                            id=str(i),
                            release=f"分页样本 {i}",
                            seeds={1: 32, 2: 0, 3: None}.get(i, i),
                        )
                        for i in range(1, 24)
                    ]
                    route.fulfill(response=response, json=data)

                pg.route(url + "/api/v2/searches", large_batch, times=1)
                click("搜索")
                rows = pg.locator("main .row")
                expect(rows).to_have_count(10)
                for i, text in enumerate(["做种 32 人", "做种 0 人", "做种未知"]):
                    expect(rows.nth(i).get_by_text(text, exact=True)).to_be_visible()
                click("下一页")
                expect(rows.first).to_contain_text("分页样本 11")
                click("下一页")
                expect(rows).to_have_count(3)
                expect(rows.last).to_contain_text("分页样本 23")
                check_widths("local-page-")
                pg.get_by_role("combobox", name="每页条数").click()
                pg.get_by_role("option", name="每页 20 条").click()
                expect(rows).to_have_count(20)
                expect(rows.first).to_contain_text("分页样本 1")
                sites = [
                    dict(
                        id=f"s{i}",
                        label=f"多选测试第{i}站",
                        kind="tv",
                        supportedKinds=["movie" if i == 9 else "tv"],
                        ready=i != 8,
                        revision=i,
                        sample=False,
                        rssOnly=i == 7,
                    )
                    for i in range(1, 10)
                ]
                pg.route(
                    url + "/api/v2/sources",
                    lambda r: r.fulfill(json={"items": sites}),
                    times=1,
                )
                pg.reload(wait_until="networkidle")
                pg.get_by_role("searchbox").fill("远岸")
                pending = []
                pg.route(url + "/api/v2/searches", lambda r: pending.append(r))
                click("全选")
                expect(pg.locator(".selection-count")).to_have_text("7项")
                assert not pending
                check_widths("search-all-")
                combo = pg.get_by_role("combobox", name="站点", exact=True)
                combo.click()
                expect(pg.get_by_role("option")).to_have_count(8)
                expect(pg.get_by_role("option").last).to_have_attribute(
                    "aria-disabled", "true"
                )
                check_layout()
                pg.keyboard.press("Escape")
                click("清空")
                expect(
                    pg.get_by_role("button", name="搜索", exact=True)
                ).to_be_disabled()
                click("全选")
                for status, payload, message in [
                    (200, dict(items=[], sources=[]), "没有匹配的资源"),
                    (
                        200,
                        dict(
                            items=[],
                            sources=[dict(site="s1", label="测试站", error="凭据失效")],
                        ),
                        "测试站 · 凭据失效",
                    ),
                    (503, dict(message="站点服务暂不可用"), "站点服务暂不可用"),
                ]:
                    with pg.expect_request(url + "/api/v2/searches"):
                        click("搜索")
                    expect(
                        pg.locator(".finder button[aria-busy=true] svg")
                    ).to_be_visible()
                    expect(pg.locator("main .loading-state")).to_have_count(0)
                    expect(
                        pg.locator(".finder button[aria-busy=true]")
                    ).to_be_disabled()
                    if status == 200 and not payload["sources"]:
                        check_widths("search-loading-")
                    assert len(pending) == 1
                    req = pending.pop()
                    assert req.request.post_data_json["sites"] == [
                        f"s{i}" for i in range(1, 8)
                    ]
                    req.fulfill(status=status, json=payload)
                    pg.get_by_text(message).wait_for()
                    expect(pg.locator("main [data-slot=spinner]")).to_have_count(0)
                    if "没有" in message:
                        check_widths("search-empty-")
                    else:
                        expect(pg.locator("main .empty")).to_have_count(0)
                pg.unroute(url + "/api/v2/searches")
            elif path == "subscriptions":
                click("添加订阅")
                pg.get_by_label("剧集或动漫名称").wait_for()
                check_widths()
                click("关闭")
            elif path == "admin/connections":

                def configured(route):
                    config = route.fetch().json()
                    config.update(mapping="/vol2/1000/Movie")
                    config["qb"].update(
                        qb_url="http://example.invalid:8085",
                        qb_user="test",
                        instance="NAS",
                        password=True,
                        directory="/vol2/1000/Movie",
                    )
                    route.fulfill(json=config)

                pg.route(url + "/api/v2/admin/connections", configured, times=1)
                pg.reload(wait_until="networkidle")
                check_widths("downloader-")
                assert pg.locator("main.content form.settings-form").count() == 1
                assert (
                    pg.get_by_role("button", name="保存配置").bounding_box()["y"]
                    < pg.locator("[name=instance]").bounding_box()["y"]
                )
                submitted = []

                def test_connection(route):
                    submitted.append(route.request.post_data_json)
                    route.fulfill(json={"message": "本地模拟测试完成"})

                pg.route(url + "/api/v2/admin/connections/qb", test_connection, times=1)
                click("只读测试")
                pg.get_by_text("本地模拟测试完成").wait_for()
                assert submitted[0]["action"] == "test"
                assert submitted[0]["directory"] == "/vol2/1000/Movie"
                click("保存配置")
                pg.get_by_text("已有订阅可能需要重新核对连接", exact=False).wait_for()
                check_widths()
                click("取消")
                pg.route(
                    "**/api/v2/admin/folders",
                    lambda r: r.fulfill(
                        json=dict(
                            root="test",
                            path="",
                            folders=[],
                            destination="/vol2/1000/Movie",
                        )
                    ),
                    times=1,
                )
                click("浏览 NAS")
                pg.get_by_text("无可浏览的子目录").wait_for()
                check_widths()
                click("选用此目录")
                click("新增目录")
                pg.get_by_role("dialog").get_by_text("目录名称").wait_for()
                check_widths()
                click("取消")
            elif path == "admin/sites":

                def eleven_sites(route):
                    site = route.fetch().json()["items"][0]
                    route.fulfill(
                        json={
                            "items": [
                                dict(
                                    site,
                                    label=f"样本站 {i}",
                                    id=f"site{i}",
                                    sample=False,
                                    domain="example.org",
                                    priority=i,
                                )
                                for i in range(1, 12)
                            ]
                        }
                    )

                sites_url = url + "/api/v2/admin/sites"
                pg.route(sites_url, eleven_sites)
                pg.reload(wait_until="networkidle")
                click("下一页")
                expect(pg.get_by_role("article")).to_have_count(1)
                check_widths("sites-page2-")
                expect(pg.locator("main .heading button")).to_have_text(
                    ["保种保护与换源", "新增站点"]
                )
                assert not pg.locator(
                    "main .pager ~ * button, main .pager ~ button"
                ).count()
                click("保种保护与换源")
                pg.get_by_text("保存保护设置").wait_for()
                click("关闭")
                click("上一页")
                expect(pg.get_by_role("article")).to_have_count(10)
                pg.unroute(sites_url, eleven_sites)
                for status, result, label in (
                    (200, {"items": []}, "暂无站点"),
                    (503, {"message": "测试站点暂不可用"}, "测试站点暂不可用"),
                ):
                    pg.route(
                        sites_url,
                        lambda r: r.fulfill(status=status, json=result),
                        times=1,
                    )
                    pg.reload(wait_until="networkidle")
                    pg.get_by_text(label).wait_for()
                    expect(pg.locator("main .pager")).to_have_count(0)
            elif path in (
                "tasks/me",
                "tasks/system",
                "admin/refill",
                "admin/scrape",
                "cleanup",
            ):
                for label in pg.get_by_role("tab").all_inner_texts()[1:]:
                    pg.get_by_role("tab", name=label).click()
                    pg.wait_for_load_state("networkidle")
                    check_widths("fnos-" if label == "飞牛授权" else None)
                    if path == "tasks/system" and label == "定时任务":
                        pg.locator(".tc-bar").get_by_text("执行历史保留").wait_for()
                        click("执行历史保留")
                        pg.get_by_text("预览影响").wait_for()
                        click("关闭")
            elif path == "admin/seed-issues":
                assert not any("/seed-issues/" in u for u in requests)
                click("详情")
                pg.get_by_text("哈希绑定", exact=False).wait_for()
                pg.screenshot(path=root / "seed-detail.png")
                click("关闭")
                pg.get_by_role("combobox", name="异常类型").click()
                pg.get_by_role("option", name="禁止清理").click()
                pg.get_by_text("没有符合条件的任务").wait_for()
                click("重置")
                pg.get_by_role("button", name="详情").wait_for()
            elif path == "admin/users":
                click("详情")
                pg.get_by_text("账号管理记录").wait_for()
                click("返回列表")
                for _ in range(2):
                    pending = []
                    pg.route(
                        "**/api/v2/admin/users?*", lambda r: pending.append(r), times=1
                    )
                    with pg.expect_request("**/api/v2/admin/users?*"):
                        click("查询")
                    expect(
                        pg.locator("main button[aria-busy=true] svg")
                    ).to_be_visible()
                    expect(pg.locator("main .empty")).to_have_count(_)
                    assert len(pending) == 1
                    pending.pop().fulfill(json=dict(items=[], total=0, nextPage=None))
                    pg.get_by_text("没有符合条件的用户").wait_for()
                    expect(pg.locator("main [aria-busy=true]")).to_have_count(0)
            elif path == "subtitles":
                pg.get_by_role("tab", name="自动字幕与来源").click()
                check_widths()
                pg.route(
                    "**/api/v2/me/subtitles?*",
                    lambda r: r.fulfill(
                        json=dict(
                            total=1,
                            items=[
                                dict(
                                    id="example",
                                    title="样本",
                                    ready=True,
                                    choiceCount=1,
                                )
                            ],
                        )
                    ),
                )
                pg.route(
                    "**/api/v2/me/subtitles/example/choices",
                    lambda r: r.fulfill(
                        json=[dict(id="c", site="测试", name="候选示例", score=80)]
                    ),
                )
                pg.reload(wait_until="networkidle")
                click("在线搜索")
                keyword = pg.locator('[name="keyword"]')
                keyword.fill("测试字幕")
                check_widths()
                click("重置")
                expect(keyword).to_have_value("")
                click("关闭")
                click("查看候选（1）")
                pg.get_by_text("候选示例", exact=False).wait_for()
                click("关闭")
            assert not errors, (path, errors)
        assert all(
            u.startswith(url + "/")
            and "webawesome" not in u.lower()
            and "web-awesome" not in u.lower()
            for u in requests
        )
        print(
            "PASS",
            len(paths),
            "routes, five widths, tabs, filters, pagination, loading, empty/error states, site selection, details, local assets",
        )
    except Exception:
        print(path, errors)
        pg.screenshot(path=root / "failed.png")
        raise
    finally:
        browser.close()
