"""Run the upstream CLI against a temporary tree. Never let it manage the library."""

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from xml.etree import ElementTree

from ..clients import Problem
from . import sync
from .engine.scripts.media_ext import is_video

SCRIPTS = Path(__file__).parent.resolve() / "engine/scripts"
KINDS = ("jav", "tmdb", "check", "match", "trial", "translate", "sync")
ALIASES = {"poster.jpg", "folder.jpg", "thumb.jpg", "fanart.jpg"}


@contextmanager
def _open_directory(parts):
    # Anchor each lookup to the previous directory, even if a name is swapped
    # for a symlink between listing a folder and opening it.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    traverse = flags | getattr(os, "O_PATH", os.O_RDONLY)
    fd = os.open("/", traverse)
    try:
        for index, part in enumerate(parts):
            mode = traverse if index < len(parts) - 1 else flags | os.O_RDONLY
            child = os.open(part, mode, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def visible(part):
    return bool(
        part
        and not part.startswith((".", "@", "#"))
        and "/" not in part
        and "\\" not in part
        and part.isprintable()
    )


def directory(root, relative):
    if not isinstance(relative, str) or (
        relative and not all(map(visible, relative.split("/")))
    ):
        raise Problem("请选择媒体根目录以内的目录")
    path = root / relative
    with _open_directory(path.parts[1:]):
        return path


def snapshot(video):
    st = video.lstat()
    if not stat.S_ISREG(st.st_mode) or not st.st_size or st.st_nlink != 1:
        raise Problem("跳过空文件或非普通文件")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def usable(path):
    return (
        not path.is_symlink()
        and path.is_file()
        and 0 < path.stat().st_size <= 20 * 1024**2
    )


def publish(stage, destination, videos, host, lock, replace_nfo, backups):
    """Publish only metadata. Use dirfd + exclusive links, including on shared PT folders."""
    changes = 0
    with lock, _open_directory(destination.parts[1:]) as fd:
        for video, before in videos.items():
            if (
                snapshot(video) != before
                or snapshot(destination / video.name) != before
            ):
                raise Problem("视频在刮削期间发生变化，已跳过写入")
        for src in sorted(stage.iterdir(), key=lambda s: s.suffix == ".nfo"):
            name = src.name
            if not usable(src):
                continue
            if not (
                (len(videos) == 1 and name in ALIASES)
                or any(
                    name
                    in {
                        v.stem + suffix
                        for suffix in (
                            ".nfo",
                            "-poster.jpg",
                            "-fanart.jpg",
                            "-thumb.jpg",
                        )
                    }
                    or (name.startswith(v.stem + "-actor-") and name.endswith(".jpg"))
                    for v in videos
                )
            ):
                continue
            body = src.read_bytes()
            is_nfo = src.suffix == ".nfo"
            if is_nfo:
                body = body.replace(os.fsencode(stage), os.fsencode(host))
                ElementTree.fromstring(body)
            elif not body.startswith((b"\xff\xd8\xff", b"\x89PNG")):
                continue
            original = replace_nfo.get(name)
            if original is not None:
                previous = destination / name
                if not usable(previous) or previous.read_bytes() != original:
                    raise Problem("NFO 已变化，取消替换")
                if original == body:
                    continue
                backups.mkdir(mode=0o700, exist_ok=True)
                (backups / f"{time.time_ns()}-{name}").write_bytes(original)
            tmp = ".cola-" + os.urandom(12).hex()
            stream = os.open(
                tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd
            )
            try:
                with os.fdopen(stream, "wb") as f:
                    f.write(body)
                    f.flush()
                    os.fchmod(f.fileno(), 0o644)
                if original is None:
                    try:
                        os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
                    except FileExistsError:
                        continue
                else:
                    os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
                changes += 1
            finally:
                try:
                    os.unlink(tmp, dir_fd=fd)
                except FileNotFoundError:
                    pass
    return changes


def run_cli(stage, work, options, preview, emit, stop):
    kind = options["kind"]
    if kind == "translate" and preview:
        for nfo in stage.glob("*.nfo"):
            emit("待检查翻译 · " + nfo.name)
        return
    if kind == "translate":
        cmd = ["retranslate_nfo.py", "--root", str(stage), "--fill"]
        if not preview:
            cmd.append("--write")
    elif kind == "jav":
        cmd = [
            "race_scrape.py",
            "--dirs",
            str(stage),
            "--jobs",
            "2",
            "--preflight-ttl",
            "600",
            "--image-policy",
            "keep",
            "--log",
            str(stage.parent / "race.log"),
        ]
    else:
        raise Problem("不支持的刮削类型")
    if kind != "translate":
        if preview:
            cmd.append("--dry")
        if not options["images"]:
            cmd.append("--no-images")
    env = {
        "PATH": os.environ["PATH"],
        "XIEYIN_DATA": str(work),
        "XIEYIN_CONCURRENCY": "3",
        "XIEYIN_TIMEOUT": "20",
        "XIEYIN_RETRIES": "1",
        "XIEYIN_TRANSLATE_PROVIDER": "bing",
        "XIEYIN_PLOT_ZH": "1" if options["translate"] else "0",
        "PYTHONUTF8": "1",
    }
    with subprocess.Popen(
        [sys.executable, "-B", "-u", str(SCRIPTS / cmd[0]), *cmd[1:]],
        cwd=stage.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    ) as process:
        deadline = time.monotonic() + 1800
        while True:
            try:
                output, _ = process.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if not stop.is_set() and time.monotonic() < deadline:
                    continue
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise Problem("已停止或执行超时")
        lines = (
            output.decode("utf-8", "replace")
            .replace(str(stage.parent), "临时目录")
            .splitlines()
        )
        emit("引擎输出已核对")
        if process.returncode or any(
            "] " + word in row for row in lines for word in ("ERROR", "MISS", "FAIL")
        ):
            raise Problem("刮削未完成，请检查匹配结果和网络")


def execute(
    options, work, lock, emit, stop, client, *, root, writable, completed, movie, guard
):
    kind, preview = options["kind"], options["preview"]
    selected = directory(root, options["folder"])
    if kind in ("match", "sync") and not client:
        raise Problem("请先登录飞牛影视")
    count = changes = failed = 0
    candidates = {}
    complete = None
    if kind == "match" and selected == root:
        raise Problem("请选择一个媒体库子目录")

    def unreadable(_):
        raise Problem("部分目录无法读取，请检查目录权限")

    for path, dirs, names in os.walk(selected, onerror=unreadable):
        if stop.is_set():
            break
        folder = Path(path)
        dirs[:] = sorted(
            d for d in dirs if visible(d) and not (folder / d).is_symlink()
        )
        if not options["recursive"]:
            dirs.clear()
        videos = [folder / n for n in names if visible(n) and is_video(n)]
        if not videos:
            continue
        shared = len(videos) > 1
        mixed = options["auto"] and any(n.lower().endswith(".nfo") for n in names)
        if mixed:
            existing = {n.casefold() for n in names}
            if not shared or len({v.stem.casefold() for v in videos}) != len(videos):
                continue
            videos = [
                v
                for v in videos
                if v.with_suffix(".nfo").name.casefold() not in existing
            ]
            if not videos:
                continue
        rel = folder.relative_to(root)
        host = Path(options["host"]) / rel
        try:
            directory(root, "" if rel == Path(".") else str(rel))
            if shared and options["auto"]:
                if complete is None:
                    complete = completed(options["settle"])
                ready = []
                for v in videos:
                    size = complete.get(str(host / v.name))
                    if size and snapshot(v)[2] == size:
                        ready.append(v)
                    else:
                        emit(f"等待 qB 确认下载完成并稳定 · {rel / v.name}")
                if not ready:
                    continue
                videos = ready
            stamps = {v: snapshot(v) for v in videos}
            if kind == "match":
                for video in videos:
                    candidates[str(host / video.name)] = (
                        video.relative_to(root),
                        len(videos),
                    )
                continue
            if kind == "check":
                for video in videos:
                    nfo = video.with_suffix(".nfo")
                    poster = video.with_name(video.stem + "-poster.jpg")
                    nfo_state = "缺 NFO"
                    if usable(nfo):
                        try:
                            ElementTree.fromstring(nfo.read_bytes())
                            nfo_state = "有 NFO"
                        except ElementTree.ParseError:
                            nfo_state = "NFO 格式错误"
                    has_image = usable(poster) or (
                        len(videos) == 1 and usable(folder / "poster.jpg")
                    )
                    emit(
                        f"{rel / video.name} · {nfo_state} · {'有海报' if has_image else '缺海报'}"
                    )
                    count += 1
                continue
            if kind in ("trial", "tmdb") and len(videos) != 1:
                raise Problem("电影目录需要恰好一个视频，避免错配")
            if len({v.stem for v in videos}) != len(videos):
                raise Problem("同一目录有同名视频")
            if any(
                n.lower().endswith((".!qb", ".part", ".aria2")) for n in names
            ) or any(
                time.time() - st[3] / 1e9 < options["settle"] * 60
                for st in stamps.values()
            ):
                emit(f"跳过未稳定目录 · {rel}")
                continue
            if kind in ("jav", "tmdb") and all(
                usable(v.with_suffix(".nfo"))
                and (
                    not options["images"]
                    or usable(v.with_name(v.stem + "-poster.jpg"))
                    or (kind == "tmdb" and usable(folder / "poster.jpg"))
                )
                for v in videos
            ):
                emit(f"已有元数据 · {rel}")
                continue
            emit(f"处理 · {rel}")
            count += 1
            with tempfile.TemporaryDirectory(dir=work) as tmp:
                stage = Path(tmp) / ("videos" if mixed else folder.name)
                stage.mkdir()
                originals = {}
                for video in videos:
                    (stage / video.name).symlink_to(video)
                    nfo = video.with_suffix(".nfo")
                    if kind == "translate" and usable(nfo):
                        originals[nfo.name] = nfo.read_bytes()
                        (stage / nfo.name).write_bytes(originals[nfo.name])
                if kind == "trial":
                    from PIL import Image

                    run_cli(
                        stage,
                        work,
                        dict(options, kind="jav", images=True),
                        False,
                        emit,
                        stop,
                    )
                    video = videos[0]
                    nfo = stage / video.with_suffix(".nfo").name
                    poster = stage / (video.stem + "-poster.jpg")
                    if not usable(poster):
                        poster = stage / "poster.jpg"
                    if (
                        not usable(nfo)
                        or not ElementTree.parse(nfo).findtext("title")
                        or not usable(poster)
                    ):
                        raise Problem("试刮未生成有效的 NFO 和海报")
                    with Image.open(poster) as image:
                        image.load()
                        emit(
                            f"试刮通过 · NFO 标题有效 · 海报 {image.width} × {image.height}"
                        )
                    continue
                if kind == "tmdb":
                    movie(stage, videos[0], options, emit)
                elif kind != "sync":
                    run_cli(stage, work, options, preview, emit, stop)
                if preview or stop.is_set():
                    continue
                guard()
                if writable:
                    if shared:
                        # A single selected file may have siblings in the actual directory.
                        for name in ALIASES:
                            (stage / name).unlink(missing_ok=True)
                    n = publish(
                        stage,
                        writable / rel,
                        stamps,
                        host,
                        lock,
                        originals,
                        work / "originals",
                    )
                    changes += n
                    emit(f"写入 {n} 个元数据文件")
                    if not n and kind != "translate":
                        raise Problem("没有生成可写入的元数据")
                guard()
                if client and options["sync"]:
                    items = {}
                    for video in videos:
                        nfo = video.with_suffix(".nfo")
                        if not usable(nfo):
                            continue
                        poster = video.with_name(video.stem + "-poster.jpg")
                        if not usable(poster) and not shared:
                            poster = folder / "poster.jpg"
                        copy = None
                        if usable(poster):
                            copy = Path(tmp) / (video.stem + ".jpg")
                            shutil.copyfile(poster, copy)
                        items[str(host / video.name)] = (nfo.read_bytes(), copy)
                    if not items:
                        raise Problem("没有可同步的同名 NFO")
                    sync.synchronize(
                        client, host, items, work / "media-backups", emit, stop
                    )
        except (
            OSError,
            Problem,
            ValueError,
            RuntimeError,
            ElementTree.ParseError,
        ) as exc:
            failed += 1
            emit(
                f"{rel} · "
                + (
                    str(exc)
                    if isinstance(exc, Problem)
                    else "处理失败，请检查挂载权限、媒体文件或飞牛授权"
                )
            )
    if kind == "match" and not stop.is_set():
        lib = sync.library(client, Path(options["host"]) / options["folder"])
        matches = sync.lookup(client, lib, candidates, stop)
        for path, (rel, files) in candidates.items():
            if len(matches[path]) == 1:
                count += 1
                label = "单片匹配" if files == 1 else "同目录多片"
            else:
                label = "未唯一匹配"
            emit(f"{label} · {rel}")
        emit(f"完整路径唯一匹配 {count} / {len(candidates)}")
        if failed:
            raise Problem("部分目录无法读取")
        return
    emit(
        f"{'视频' if kind == 'check' else '目录'} {count} · 写入 {changes} · 异常 {failed}"
    )
    if failed:
        raise Problem("部分目录未完成")
