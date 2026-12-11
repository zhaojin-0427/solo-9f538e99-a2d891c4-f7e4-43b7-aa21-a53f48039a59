# canuds — zero third-party dependencies, Python standard library only.
# Python 3.11+ is required (developed and tested on 3.11; works on 3.12/3.13).
FROM python:3.12-alpine

# Keep the image lean and deterministic; the parser uses only the stdlib.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CANUDS_HOST=0.0.0.0 \
    CANUDS_PORT=8080 \
    TMPDIR=/tmp

WORKDIR /app

# Copy only the package (tests, fixtures and tooling are not needed to serve).
COPY canuds /app/canuds

# Run as an unprivileged user; upload spool files land in /tmp (sticky world-writable).
RUN addgroup -S canuds && adduser -S -G canuds canuds

USER canuds

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=5s --start-period=3s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:${CANUDS_PORT}/healthz', timeout=3).status == 200 else 1)"

# Default: HTTP API. Override the command for CLI use, e.g.
#   docker run --rm -v "$PWD/samples:/data:ro" canuds-api \
#       python -m canuds parse /data/valid/obd_session.log -o /tmp/result.json
CMD ["python", "-m", "canuds", "serve", "--host", "0.0.0.0", "--port", "8080"]
