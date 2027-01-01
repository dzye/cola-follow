FROM python:3.13-alpine@sha256:758d04216452bb905dc25d2c34792b88c111eb4306b754a4cabb655293fca8a5
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/cola
COPY requirements.txt ./
RUN grep -E '^(cryptography|Pillow|cffi|pycparser)==' requirements.txt > receiver.txt \
    && pip install --no-cache-dir --only-binary=:all: -r receiver.txt \
    && mkdir -p /probe /report && chown 1000:1000 /report && chmod 700 /report
COPY checkin/__init__.py checkin/bridge.py checkin/bridge_server.py \
     checkin/nas.py checkin/admin.py checkin/direct.py \
     checkin/http_api.py checkin/http_retro.py checkin/recognize.py \
     checkin/core.py checkin/nexus.py checkin/retrotoon.py ./checkin/
COPY checkin/chrome/stations.json ./checkin/chrome/
# Optional local management socket for Cola 2.0. Keep the standalone default.
COPY v2/receiver.py ./
COPY v2/cola2/__init__.py v2/cola2/site_login.py v2/cola2/seed_sources.py v2/cola2/anime_detail.py ./cola2/
USER 1000:1000
EXPOSE 8799
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8799/healthz', timeout=3).close()" || exit 1
CMD ["python", "-m", "checkin.bridge_server"]
