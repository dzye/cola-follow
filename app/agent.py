"""Agent-facing operations. Credentials for COLAPT and qBittorrent stay here."""

import re

from .cleanup import policy
from .clients import Problem, valid_path
from .tracker import public_media, search_media


def series_folder_path(parent, title):
    # Keep the same folder naming rules as the subscription form in app.js.
    folder = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', '_', str(title or "未命名剧集"))
    folder = re.sub(r'\s+', ' ', folder).strip().strip('.')[:100] or "未命名剧集"
    return valid_path((parent.rstrip('/') or '') + '/' + folder)


class AgentOperations:
    def __init__(self, app):
        self.app = app
        self.store = app.store

    def search(self, query, page):
        query = query.strip()
        if not query or len(query) > 160 or any(ord(c) < 32 for c in query):
            raise Problem("请填写不超过 160 字的剧名")
        if type(page) is not int or not 1 <= page <= 9999:
            raise Problem("搜索页码无效")
        config = self.store.config()
        if not config.get("api_key"):
            raise Problem("请先在 Cola 连接设置中保存 COLAPT 和 qBittorrent 信息")
        media, pages = search_media(self.app.site_factory(config["api_key"]), query, page)
        self.store.cache_agent_media(media)
        return {"items": [public_media(item) for item in media], "page": page, "pages": pages,
                "hint": "搜索结果保存 24 小时；请选择准确的作品和季号。"}

    def directories(self):
        config = self.store.config()
        items = []
        if config.get("save_path"):
            items.append({"id": 0, "name": "默认目录", "path": config["save_path"]})
        items.extend(self.store.directories())
        return {"directories": items,
                "hint": "创建订阅时选择父目录，Cola 会自动追加剧名作为子目录。"}

    def subscriptions(self):
        result = self.store.dashboard()
        self.app.cleanup.dashboard(result)
        return {"subscriptions": result["subscriptions"], "cleanup_ready": result["cleanup_ready"]}

    def create(self, media_id, season, mode, start, resolutions, directory_id, cleanup_days=0, confirm_cleanup=False):
        if not self.store.config().get("api_key"):
            raise Problem("请先在 Cola 连接设置中保存 COLAPT 和 qBittorrent 信息")
        if not isinstance(media_id, str) or not media_id or len(media_id) > 512 or any(ord(c) < 32 for c in media_id):
            raise Problem("作品编号无效，请重新搜索")
        media = self.store.cached_agent_media(media_id)
        if not media:
            raise Problem("搜索结果不存在或已过期，请重新搜索")
        if mode not in ("future", "latest", "from"):
            raise Problem("请选择只追后续更新、从最新一集开始或从指定集开始")
        if mode in ("future", "latest") and start is not None:
            raise Problem("只追后续更新或从最新一集开始时，起始集必须留空")
        if mode == "from" and (type(start) is not int or not 1 <= start <= 9999):
            raise Problem("从指定集开始时，起始集须为 1 至 9999")
        if type(directory_id) is not int or directory_id < 0:
            raise Problem("下载目录编号无效，请先查询目录")
        directories = self.directories()["directories"]
        directory = next((item for item in directories if item["id"] == directory_id), None)
        if not directory:
            raise Problem("找不到选择的下载目录，请重新查询")
        path = series_folder_path(valid_path(directory["path"]), media["title"])
        cleanup = policy({"days": cleanup_days})
        if cleanup_days and confirm_cleanup is not True:
            raise Problem("开启自动清理会在到期后删除 qBittorrent 任务和 NAS 文件，请确认后再创建")
        sub_id = self.app.subscribe_media(media, {"season": season, "mode": mode, "start": start,
                                                  "resolutions": resolutions, "save_path": path, "cleanup": cleanup})
        notice = (f"保留 {cleanup_days} 天，符合条件的任务和 NAS 文件到期后会自动删除。"
                  if cleanup_days else "自动清理已关闭。")
        return {"id": sub_id, "media_id": media_id, "title": media["title"], "season": season,
                "mode": mode, "start": start, "resolutions": resolutions,
                "directory": directory["name"], "save_path": path, "cleanup": cleanup,
                "message": "订阅已创建，Cola 将安排首次检查。" + notice}

    def change_subscription(self, sub_id, action):
        self.app.action("/api/subscription", {"id": sub_id, "action": action})
        cleanup = policy(self.app.cleanup._rule(sub_id))
        message = "已暂停追更" if action == "pause" else "已恢复追更"
        if cleanup["days"]:
            message += f"，自动清理仍会按 {cleanup['days']} 天保留规则执行"
        return {"id": sub_id, "message": message, "cleanup": cleanup}
