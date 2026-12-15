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
#
# GPU video encoding (VAAPI): ffmpeg here already has h264_vaapi; on amd64 the
# image also carries Intel's VA driver (intel-media-driver, plus its gmmlib
# dependency, about 40 MB; Alpine's build includes Intel's pre-built shader
# kernels, i.e. upstream's default "Full Feature Build"). It does nothing until a
# GPU is passed in with docker-compose.hwaccel.yml; without one every build is
# software. Alpine builds it for x86_64 only, hence the TARGETARCH test. AMD is
# not shipped (RL-48). LIBVA_DRIVER_NAME is deliberately not set: libva picks the
# driver from the GPU's PCI ID, and you can set it yourself to override.
ARG TARGETARCH
RUN apk upgrade --no-cache \
    && apk add --no-cache ffmpeg~=8.1 tini~=0.19 \
    && if [ "$TARGETARCH" = "amd64" ]; then apk add --no-cache intel-media-driver~=26.2; fi

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY VERSION ./
COPY CHANGELOG.md ./
COPY webapp ./webapp

# Run as an unprivileged user; /app/data is where a fresh volume mounts.
RUN adduser -D -u 1000 app \
    && mkdir -p /app/data \
    && chown -R app:app /app
USER 1000

ENV PYTHONUNBUFFERED=1
# Tells the build log why a GPU probe failed ("the image ships Intel's driver only").
ENV REOLAPSE_CONTAINER=1
EXPOSE 8080

# Health check targets the web role. The capture/scheduler services don't
# serve HTTP, so docker-compose disables the check for them.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/api/videos', timeout=5)"]

# Default process; docker-compose overrides `command` per service.
ENTRYPOINT ["tini", "--"]
CMD ["python", "capture.py", "--loop"]
