"""Read-only metadata checks. Never use a candidate path to authorize a claim."""

import hashlib
import json
import os
import stat


def segments(path, absolute):
    if not isinstance(path, str) or path.startswith("/") != absolute:
        raise ValueError("invalid path")
    parts = path[int(absolute) :].split("/")
    if any(
        not n or n.startswith(".") or not n.isprintable() or chr(92) in n for n in parts
    ):
        raise ValueError("unsafe path")
    return parts


def check_file(root, relative, size):
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in segments(root, True) + relative[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        info = os.stat(relative[-1], dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return "unsafe"
        return "ok" if info.st_size == size else "size"
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unsafe"
    finally:
        os.close(fd)


def signature(task):
    payload = [
        task[k] for k in ("hash", "save_path", "added_on", "state", "progress", "files")
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def inspect_files(task, config):
    evidence = {"signature": signature(task), "files": []}
    try:
        prefix = segments(config.get("qb_root"), True)
        path = segments(task["save_path"], True)
        if path[: len(prefix)] != prefix:
            return evidence
        relative = path[len(prefix) :]
        aliases = config.get("directory_aliases", {})
        alternate = None
        if relative and relative[0] in aliases:
            new = segments(aliases[relative[0]], False)
            if len(new) != 1:
                raise ValueError()
            alternate = new + relative[1:]
        for f in task["files"]:
            if f["priority"] <= 0:
                continue
            parts = segments(f["name"], False)
            status = check_file(config["media_root"], relative + parts, f["size"])
            alt = None
            if status == "missing" and alternate:
                alt = check_file(config["media_root"], alternate + parts, f["size"])
            evidence["files"].append([f["index"], status, alt])
    except (ValueError, KeyError, OSError):
        evidence["files"] = []
    return evidence


def file_verdict(task):
    if task["state"] not in ("uploading", "forcedUP", "stalledUP"):
        return "inactive_seed"
    selected = [f for f in task["files"] if f["priority"] > 0]
    if (
        task["progress"] != 1
        or not selected
        or any(f["progress"] != 1 for f in selected)
    ):
        return "incomplete"
    evidence = task.get("evidence") or {}
    if not isinstance(evidence, dict) or evidence.get("signature") != signature(task):
        return "unverified"
    checks = evidence.get("files")
    if not isinstance(checks, list) or any(
        not isinstance(c, list) or len(c) != 3 for c in checks
    ):
        return "unverified"
    if [c[0] for c in checks] != [f["index"] for f in selected]:
        return "unverified"
    if all(status == "ok" for _, status, _ in checks):
        return "matched"
    if all(status == "missing" and alt == "ok" for _, status, alt in checks):
        return "renamed"
    if any(status == "unsafe" for _, status, _ in checks):
        return "unverified"
    if any(status == "size" for _, status, _ in checks):
        return "size_mismatch"
    return "files_missing"
