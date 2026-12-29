"""Read-only season progress. Completion never grants ownership or affects reservations."""
import json
from collections import defaultdict

from . import pack_cleanup
from .episodes import format_episodes


class DownloadProgress:
    """Share one background qB lookup between both independently paginated lists."""

    def __init__(self, result):
        self.hashes, self.file_keys = set(), set()
        self.tagged = set()
        self.external = defaultdict(set)
        self.retained = {}
        self.sources = defaultdict(list)
        for job in result["history"]:
            if job.get("other_downloader"):
                continue
            if job["state"] in ("sent", "existing") and not (job["cleanup"] or {}).get("detached"):
                self.hashes.add(job["hash"])
                if job.get("source") == "manual":
                    self.tagged.add((job["hash"], job["tag"]))
                if pack := job.get("pack"):
                    self.file_keys.add((job["hash"], pack["index"], pack["name"], pack["size"]))
        for row in result.pop("_sources"):
            value, season = row["hash"], row["season"]
            numbers = set(json.loads(row["numbers"]))
            if row["retained"]:
                key = ("retained", row["save_path"], row["retained"])
                self.retained[key] = row
            else:
                self.hashes.add(value)
                if row["pack_json"]:
                    pack = json.loads(row["pack_json"])
                    key = (value, pack["index"], pack["name"], pack["size"])
                    self.file_keys.add(key)
                elif row["external"] or len(numbers) > 1:
                    # This also covers legacy jobs for an entire season in one row.
                    self.external[value].add(season)
                    key = (value, season)
                    self.file_keys.add(key)
                else:
                    key = value
            self.sources[row["sid"]].append((value, key, numbers))

    def check_retained(self, statuses):
        # Per-episode cleanup detaches the shared task. Check the remaining files
        # against the snapshot using metadata only, off the HTTP thread.
        for key, row in self.retained.items():
            intact = pack_cleanup.retained_file_present(row)
            statuses[key] = {"kind": "complete" if intact else "unknown"}

    def apply(self, subscriptions, statuses, failed):
        for sub in subscriptions:
            episodes, checking, unavailable = set(), set(), set()
            attempts = {r["n"]: r for r in sub.get("retries", [])}
            for value, key, numbers in self.sources[sub["id"]]:
                retained = key in self.retained
                task = statuses.get(key if retained else value)
                for n in numbers & attempts.keys():
                    if task and not failed:
                        attempts[n]["download"] = (statuses.get(key) or task)["kind"]
                if failed and not retained:
                    unavailable.update(numbers)
                    continue
                if task is None or task["kind"] in ("checking", "moving"):
                    checking.update(numbers)
                    continue
                if task["kind"] in ("missing", "error"):
                    continue
                # Old single-episode records can reference the very same manual
                # torrent. Its overall 100% cannot override a deselected video.
                if key == value and sub["season"] in self.external.get(value, ()):
                    key = (value, sub["season"])
                status = statuses.get(key)
                if not status:
                    checking.update(numbers)
                elif status["kind"] == "unknown":
                    unavailable.update(numbers)
                elif status["kind"] == "pack":
                    episodes.update(numbers & status["complete"])
                    unavailable.update(numbers - status["found"])
                elif status["kind"] == "complete":
                    episodes.update(numbers)
            # A second copy still being checked must not hide an already confirmed episode.
            for n, attempt in attempts.items():
                if n in episodes:
                    attempt["download"] = "complete"
                elif n in checking or n in unavailable:
                    attempt["download"] = "unknown"
            state = "unavailable" if unavailable - episodes else "checking" if checking - episodes else "ready"
            sub.update(downloaded=len(episodes), downloaded_episodes=sorted(episodes),
                       downloaded_label=format_episodes(episodes), download_status=state)
