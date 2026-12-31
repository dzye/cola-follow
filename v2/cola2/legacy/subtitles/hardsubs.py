"""Detect changing, centered Chinese dialogue in the picture. Never save frames or text."""

import os
import re
import shutil
import subprocess
import time
from difflib import SequenceMatcher

from ..clients import Problem
from .media import local_input

WIDTH = 1280
# Bright SDR lettering and dimmer HDR lettering on a dark outline.
PALETTES = tuple(
    bytes(255 if value < cutoff else 0 for value in range(256))
    for cutoff in (220, 185, 145, 115)
)
SAMPLES = 32


def available():
    if not shutil.which("ffmpeg") or not shutil.which("tesseract"):
        return False
    try:
        languages = subprocess.check_output(
            ["tesseract", "--list-langs"], timeout=5, stderr=subprocess.STDOUT
        )
        return {b"chi_sim", b"chi_tra"}.issubset(languages.splitlines())
    except (OSError, subprocess.SubprocessError):
        return False


def band(gray):
    """Find dense rows of thin strokes near the center and trim unrelated scenery."""
    height = len(gray) // WIDTH
    mid = WIDTH // 2
    best, center, pixels = 105, 0, None
    for palette in PALETTES:
        binary = gray.translate(palette)
        scores = []
        for offset in range(mid, len(binary), WIDTH):
            row = binary[offset - 160 : offset + 160]
            scores.append(row.count(b"\xff\x00") - row.count(0) / 12)
        for y in range(14, height - 14):
            score = sum(scores[y - 14 : y + 15])
            if score > best:
                best, center, pixels = score, y, binary
    if pixels is None:
        return
    stripe = pixels[max(0, center - 22) * WIDTH : (center + 23) * WIDTH]
    # Large blank gaps on either side delimit a centered line.
    columns = bytes(1 if stripe[x::WIDTH].count(0) >= 2 else 0 for x in range(WIDTH))
    left = max(mid - 460, columns.rfind(bytes(18), 0, mid - 42) + 10)
    right = columns.find(bytes(18), mid + 42)
    right = min(mid + 460, right + 8 if right >= 0 else WIDTH)
    data = b"".join(stripe[i + left : i + right] for i in range(0, len(stripe), WIDTH))
    header = f"P5\n{right - left} {len(stripe) // WIDTH}\n255\n".encode()
    return header + data, center / height, pixels, left


def recognize(image, *, left=0, sparse=False):
    tsv = subprocess.check_output(
        [
            "tesseract",
            "stdin",
            "stdout",
            "-l",
            "chi_sim+chi_tra",
            "--psm",
            "11" if sparse else "7",
            "tsv",
        ],
        input=image,
        stderr=subprocess.DEVNULL,
        timeout=6,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    if not tsv.startswith(b"level\tpage_num\t"):
        raise Problem("OCR 未返回有效的文字坐标")
    rows = {}
    for line in tsv.decode().splitlines():
        fields = line.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5" or float(fields[10]) < 65:
            continue
        x, y, w, h = map(int, fields[6:10])
        chars = re.findall("[一-鿿]", fields[11])
        if chars and w > 0 and h > 0:
            rows.setdefault(tuple(fields[2:5]), []).append((x, y, w, h, chars))
    for row in rows.values():
        for run in contiguous(row):
            if len(run) < 3:
                continue
            center = left + sum(x for _, x, _ in run) / len(run)
            if abs(center - WIDTH / 2) <= 130:
                yield (
                    "".join(c for c, _, _ in run),
                    sum(y for _, _, y in run) / len(run),
                )


def contiguous(row):
    """An OCR line can span unrelated objects. Count only nearby, aligned boxes."""
    run = []
    right = previous_mid = previous_height = 0
    for x, y, w, h, chars in sorted(row):
        mid = y + h / 2
        if run:
            scale = max(h, previous_height)
            if x - right > 3 * scale or abs(mid - previous_mid) > 0.6 * scale:
                yield run
                run = []
        run.extend((c, x + w / 2, mid) for c in chars)
        right, previous_mid, previous_height = x + w, mid, h
    if run:
        yield run


def sample(fd, sec):
    gray = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "2",
            "-filter_threads",
            "1",
            "-ss",
            f"{sec:.3f}",
            "-noaccurate_seek",
            *local_input(fd),
            "-map",
            "0:V:0",
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            "1",
            "-vf",
            f"crop=iw:trunc(ih*0.31/2)*2:0:ih-oh,scale={WIDTH}:'min(320,trunc(ih*{WIDTH}/iw/2)*2)',format=gray",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
        pass_fds=(fd,),
        stderr=subprocess.DEVNULL,
        timeout=15,
    )
    if not 30 * WIDTH <= len(gray) <= 320 * WIDTH or len(gray) % WIDTH:
        raise Problem("无法读取画面")
    region = band(gray)
    if region:
        image, y, pixels, left = region
        for text, _ in recognize(image, left=left):
            return [(text, y)]
        # A second row (e.g. English) may be the strongest. Look at both rows together.
        height = len(gray) // WIDTH
        full = f"P5\n{WIDTH} {height}\n255\n".encode() + pixels
        return [(text, pos / height) for text, pos in recognize(full, sparse=True)]
    return []


def detect(fd, duration):
    if not available():
        return "硬字幕待确认，请检查 FFmpeg、Tesseract 和简繁中文模型"
    seen = {}
    failures = 0
    deadline = time.monotonic() + 150
    # A coprime step distributes even the first few probes across the feature.
    for i in range(SAMPLES):
        if time.monotonic() >= deadline:
            return "硬字幕抽样超时，待确认"
        sec = duration * (0.12 + 0.76 * ((5 + i * 11) % SAMPLES) / SAMPLES)
        try:
            lines = sample(fd, sec)
        except (OSError, ValueError, subprocess.SubprocessError, Problem):
            # A slow NAS seek can fail in isolation. Partial scans can prove presence, never absence.
            failures += 1
            if failures >= 3:
                return "硬字幕抽样失败，待确认"
            continue
        for text, y in lines:
            # Ignore a fixed watermark even when OCR drops a character between frames.
            if any(SequenceMatcher(None, text, old).ratio() >= 0.75 for old in seen):
                continue
            seen[text] = y
            if sum(abs(pos - y) <= 0.075 for pos in seen.values()) >= 3:
                return (
                    f"已有中文硬字幕（抽查 {i + 1 - failures} 帧，至少 3 处不同对白）"
                )
            break
    if failures:
        return "硬字幕抽样不完整，待确认"
    return "疑似中文硬字幕，待确认" if seen else ""
