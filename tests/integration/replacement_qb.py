"""Offline source replacement with real qB. No NAS mount or cleanup permission.

docker run --rm --network none --pull=never --entrypoint python3 \
  -v "$PWD/app:/test/app:ro" -v "$PWD/tests/integration:/test/checks:ro" \
  -w /test qbittorrentofficial/qbittorrent-nox:latest -B -m checks.replacement_qb
"""

import json
import os
import secrets
from pathlib import Path

from app.clients import standard_video_name
from app.server import Application
from app.state import Store
from .cleanup_qb import local_downloader, make_torrent, wait_for


def run(root, qb, config):
    store = Store(root / "state")
    store.save_config(config)
    app = Application(store, "offline")
    title = "换源测试"
    media = Path(config["save_path"]) / title
    media.mkdir(parents=True)
    sid = store.add_sub({"media_id": "test", "title": title}, 1, 1, [], str(media))
    sub = store.current(sid)
    torrents = {}

    class Site:
        def torrent(self, rid):
            return torrents[rid]

    def release(rid, episode):
        name = standard_video_name(title, 1, episode, ".mkv")
        torrents[rid], value = make_torrent(name, secrets.token_bytes(1024**2))
        return dict(id=rid, release_name=name, info_hash=value)

    def current(jid):
        return store.rows("SELECT * FROM jobs WHERE id=?", (jid,))[0]

    def deliver(jid):
        wait_for(lambda: app.tracker.deliver(current(jid), Site(), qb, sub), "task unconfirmed")
        assert current(jid)["state"] == "sent", current(jid)

    for episode in (1, 2):
        first, second = release(episode, episode), release(episode + 2, episode)
        old, new = first["info_hash"], second["info_hash"]
        jid = store.reserve(sub, first, {episode}, old, str(episode))["id"]
        deliver(jid)
        wait_for(lambda: qb.find(old)["state"] == "stalledDL", "expected offline torrent")
        tag = qb.find(old)["tags"]
        assert tag.startswith("colafollow-") and len(tag) == 43, tag
        assert app.tracker.plan_replacement(current(jid), second, Site(), qb)
        if episode == 1:
            # The user removes and re-adds the *same* torrent in the *same* directory.
            qb.remove_without_files(old)
            wait_for(lambda: not qb.find(old), "old task still present")
            qb.add(torrents[episode], str(media))
            wait_for(lambda: qb.find(old) and qb.find(old)["state"] == "stalledDL", "manual task absent")
            app.tracker.continue_replacement(current(jid), sub, qb)
            assert not current(jid)["replacement_json"] and not qb.find(new)
            assert qb.find(old)["state"] == "stalledDL" and qb.files(old)[0]["name"] == first["release_name"]
            print("PASS manually re-added torrent unchanged", flush=True)
        else:
            def replaced():
                app.tracker.continue_replacement(current(jid), sub, qb)
                job = current(jid)
                assert job["replacement_json"] or job["prepare_new"], job
                return job["prepare_new"]

            wait_for(replaced, "old task was not replaced")
            assert not qb.find(old)
            deliver(jid)
            assert qb.find(new)["tags"] != tag
            assert qb.find(new)["state"] not in ("stoppedDL", "error", "missingFiles")
            assert json.loads(current(jid)["speed_json"])["switches"] == 1
            print("PASS replacement, fresh task tag and restart without cleanup mount", flush=True)


if __name__ == "__main__":
    up = {dev.parent.name for dev in Path("/sys/class/net").glob("*/flags") if int(dev.read_text(), 16) & 1}
    assert up <= {"lo"} and not os.getenv("COLA_MEDIA_ROOT")
    root = Path("/tmp/cola-replace")
    with local_downloader(root) as (qb, config):
        run(root, qb, config)
