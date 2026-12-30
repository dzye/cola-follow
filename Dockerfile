FROM python:3.13-alpine@sha256:758d04216452bb905dc25d2c34792b88c111eb4306b754a4cabb655293fca8a5
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8787
LABEL org.opencontainers.image.licenses="GPL-3.0-or-later"
WORKDIR /opt/cola
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
RUN apk add --no-cache libarchive
RUN apk add --no-cache tesseract-ocr tesseract-ocr-data-chi_sim tesseract-ocr-data-chi_tra \
    && tesseract --list-langs | grep -qx chi_sim \
    && tesseract --list-langs | grep -qx chi_tra
RUN apk add --no-cache curl ffmpeg
RUN mkdir -p /data && chown 1000:1000 /data && chmod 700 /data
COPY LICENSE ./LICENSE
COPY app ./app
COPY skills/cola-follow ./skills/cola-follow
USER 1000:1000
VOLUME ["/data"]
EXPOSE 8787 8788
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=3).close()" || exit 1
CMD ["python", "-m", "app.server"]
