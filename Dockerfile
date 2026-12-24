# Runs the app on any host that can run a container.
# Run exactly ONE instance: the sync and reminder scheduler runs inside the app.

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PRODUCTION=true \
    DATABASE_URL=sqlite:////data/app.db \
    LOG_DIR=/data/logs \
    PORT=8000

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY email_templates.toml docker/start.py ./

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown appuser:appuser /data

# The database and logs live here. Attach persistent storage to this path, or
# everything is lost on each new deployment.
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=4)"

# start.py gives the app user ownership of /data, then runs the server as that user.
CMD ["python", "start.py"]
