# CodeArmor API.
#
# The image installs requirements.txt minus the development-only tools
# (tests, linters, the static analysers). Nothing in app/ imports them at
# runtime - the static-analysis package is not wired into the pipeline - and
# leaving them out keeps the image small and avoids semgrep, which may not
# ship a wheel for every architecture, on Oracle's ARM (aarch64) machines.
FROM python:3.11.9-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN grep -viE '^(semgrep|bandit|pylint|astroid|isort|mccabe|dill|pytest|pytest-asyncio|stevedore)==' requirements.txt \
        > requirements.runtime.txt \
    && pip install -r requirements.runtime.txt \
    && rm requirements.runtime.txt

COPY app ./app
COPY run.py ./

# Never run as root inside the container.
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin codearmor \
    && chown -R codearmor:codearmor /app
USER codearmor

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

# One worker: rate limits and in-flight reviews live in process memory.
# Proxy headers are trusted from any address because the API is reachable only
# on the compose network, behind Caddy; it publishes no port of its own.
CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", \
     "--timeout-keep-alive", "75", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
