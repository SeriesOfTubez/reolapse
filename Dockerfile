# Alpine base: far smaller and a much lower CVE surface than debian-slim for a
# workload that just needs Python + ffmpeg. Dependabot bumps the digest along
# with the tag.
FROM python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89

# ffmpeg for encoding, tini for correct signal handling as PID 1.
# `apk upgrade` first: the base image pins OS packages at whatever it shipped
# with, so patched versions of pre-installed packages (libuuid/util-linux, most
# recently) are only picked up if we ask for them — waiting on an upstream
# python:3.12-alpine rebuild leaves known-fixed CVEs in the image.
# The ~= pins hold ffmpeg and tini to the minor line the image was tested with
# while still taking Alpine's patch rebuilds (an exact pin breaks the build as
# soon as Alpine retires that revision).
RUN apk upgrade --no-cache && apk add --no-cache ffmpeg~=8.1 tini~=0.19

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY VERSION ./
COPY webapp ./webapp

# Run as an unprivileged user; /app/data is where a fresh volume mounts.
RUN adduser -D -u 1000 app \
    && mkdir -p /app/data \
    && chown -R app:app /app
USER 1000

ENV PYTHONUNBUFFERED=1
EXPOSE 8080

# Health check targets the web role. The capture/scheduler services don't
# serve HTTP, so docker-compose disables the check for them.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/api/videos', timeout=5)"]

# Default process; docker-compose overrides `command` per service.
ENTRYPOINT ["tini", "--"]
CMD ["python", "capture.py", "--loop"]
