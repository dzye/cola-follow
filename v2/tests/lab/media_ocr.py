"""Generate a synthetic, silent OCR test stream. Pipe to an isolated, networkless v2 image."""

import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

font = ImageFont.truetype(sys.argv[1], 32)
lines = [
    "今天我们一起去公园",
    "远处的山上开满了鲜花",
    "请把窗户打开一下",
    "明天下午在车站见",
    "天气很好适合散步",
    "过了小桥就是图书馆",
    "昨晚下了一场大雨",
    "出发之前记得带水",
]
video = bytearray()
for text in lines:
    frame = Image.new("L", (1280, 720), color=18)
    ImageDraw.Draw(frame).text((640, 637), text, font=font, fill=255, anchor="mm")
    video.extend(frame.tobytes())
subprocess.run(
    [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pixel_format",
        "gray",
        "-video_size",
        "1280x720",
        "-framerate",
        "1",
        "-i",
        "pipe:0",
        "-c:v",
        "ffv1",
        "-g",
        "1",
        "-f",
        "matroska",
        "pipe:1",
    ],
    input=video,
    check=True,
)
