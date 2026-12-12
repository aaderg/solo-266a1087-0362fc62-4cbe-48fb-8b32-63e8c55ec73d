# Recording archive service — Python stdlib only, no pip dependencies.
FROM python:3.11-slim-bookworm

WORKDIR /app

# Application code and static web UI.
COPY app ./app
COPY web ./web

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ARCHIVE_DATA_DIR=/data \
    WEB_DIR=/app/web \
    HOST=0.0.0.0 \
    PORT=8000 \
    ALT_PORT=8080

RUN mkdir -p /data

EXPOSE 8000 8080

# The compose file defines a richer healthcheck; keep a sensible default here.
HEALTHCHECK --interval=5s --timeout=5s --start-period=3s --retries=20 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4); sys.exit(0 if r.status == 200 else 1)"

CMD ["python", "-m", "app.server"]
