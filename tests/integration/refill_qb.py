"""Run as checks.refill_qb using the network-isolated command from cleanup_qb."""
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

from app.server import Application, Store
from app.source_clients import Candidate
from .cleanup_qb import bencode, local_downloader, make_torrent, wait_for, complete


def check(root, qb, config):
    db = Store(root / "state")
    db.save_config(config)
    Path(config["save_path"]).mkdir()
    app = Application(db, "offline", qb_factory=lambda _: qb)
    settings = app.sources.settings
    settings.baseline = root / "missing"
    settings.credentials(dict(site="bao", credential="offline"))
    payload = b"test" * 100000
    raw, digest = make_torrent("refill.mkv", payload)
    raw = b"d8:announce" + bencode(b"https://tracker.ptsbao.club/announce") + raw[1:]
    row = Candidate("1", "test", 5, free=True, size=len(payload), digest=digest, hr=0)
    detail = dict(id=1, size=row.size, hash=digest, hr=0, promotion_info=dict(down_multiplier=0),
                  download_url="/download.php?downhash=test")
    catalogs = app.sources.catalogs
    catalogs.search = Mock(return_value=([row], False))
    catalogs.get = Mock(side_effect=[json.dumps(dict(ret=0, data=dict(data=detail))).encode(), raw])
    service = app.refill
    cfg = dict(service.policy(), enabled=["bao"], consecutive=1, reserve_gb=0, days=1)
    service.save(dict(minimum=3, policy=cfg))
    service.cycle()
    assert not service.policy()["auto_enabled"] and not qb.find(digest)
    catalogs.search.assert_not_called()
    service.save(dict(minimum=3, policy=dict(service.policy(), auto_enabled=True)))
    print("space", qb.free_space_at(cfg["directory"]), flush=True)
    service.cycle()
    print(service.messages, flush=True)
    wait_for(lambda: qb.find(digest), "missing refill", timeout=5)
    service.cycle()
    job, = db.rows("SELECT * FROM seed_jobs")
    row = qb.find(digest)
    print({k: row.get(k) for k in ("ratio_limit", "seeding_time_limit", "inactive_seeding_time_limit", "download_path", "auto_tmm")}, flush=True)
    assert job["state"] == "active" and row["tags"] == job["tag"]
    assert row["save_path"] == job["path"] and not row["auto_tmm"]
    assert all(row[k] == -1 for k in ("ratio_limit", "seeding_time_limit", "inactive_seeding_time_limit"))
    Path(job["path"]).mkdir(parents=True, exist_ok=True)
    complete(qb, digest, Path(job["path"]) / "refill.mkv", payload)
    service.cycle()
    assert len(qb.seeding_rows()) == 1 and catalogs.get.call_count == 2 and catalogs.search.call_count == 1
    assert not app.seeding.latest["error"]
    print("PASS refill space, ownership, limits, recheck and duplicate prevention")
    # No network. Simulate only the tracker response, a surplus and the due date.
    service.save(dict(minimum=1, policy=service.policy()))
    current, = qb.seeding_rows()
    current["trackers"] = [dict(url="https://tracker.ptsbao.club/announce", status=2)]
    rows = [current]
    with patch.object(qb, "seeding_rows", return_value=rows), patch("app.refill_retention.time") as clock:
        clock.time.return_value = time.time() + 90000
        service.cycle()
        assert qb.find(digest)
        rows.append(dict(current, hash="1"*40, infohash_v1="1"*40, infohash_v2=""))
        service.save(dict(minimum=1, policy=dict(service.policy(), auto_enabled=False)))
        service.cycle()
        assert qb.find(digest)
        service.save(dict(minimum=1, policy=dict(service.policy(), auto_enabled=True)))
        service.cycle()
        print(service.messages, flush=True)
    wait_for(lambda: qb.find(digest) is None and not (Path(job["path"]) / "refill.mkv").exists(),
             "real qB did not remove the eligible refill", timeout=4)
    print("PASS minimum kept until surplus, then expired refill task and file removed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, local_downloader(Path(tmp)) as (qb, config):
        with patch.dict(os.environ, COLA_QB_ROOT=config["save_path"], COLA_MEDIA_ROOT=config["save_path"]):
            check(Path(tmp), qb, config)
