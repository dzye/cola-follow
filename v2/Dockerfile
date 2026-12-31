ARG UI_SOURCE=ui
FROM node:22-alpine AS ui
WORKDIR /ui
COPY web/package.json web/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY web/index.html web/tsconfig.json web/vite.config.mjs ./
COPY web/src ./src
RUN npm run build

FROM scratch AS prebuilt
COPY web/dist /ui/dist

FROM ${UI_SOURCE} AS selected

FROM python:3.13-alpine
LABEL org.opencontainers.image.licenses="GPL-3.0-or-later"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /service
RUN apk add --no-cache libarchive ffmpeg curl tesseract-ocr tesseract-ocr-data-chi_sim tesseract-ocr-data-chi_tra
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt && \
    python -c "import sqlite3; assert sqlite3.sqlite_version_info >= (3,51,3)" && \
    mkdir .runtime && chown 1000:1000 .runtime && chmod 700 .runtime
COPY cola2/ cola2/
COPY --from=selected /ui/dist web/dist
ARG COLA_PROFILE=preview
ENV COLA2_PROFILE=$COLA_PROFILE
USER 1000:1000
EXPOSE 18779
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:18779/healthz',timeout=3).close()"
CMD ["python","-m","uvicorn","cola2.api:app","--no-access-log","--no-proxy-headers","--host","0.0.0.0","--port","18779","--workers","1"]

