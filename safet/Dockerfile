FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 xvfb xauth && rm -rf /var/lib/apt/lists/*
RUN uv sync --frozen --no-dev --no-install-project
# Chromium + its system libraries, matched to the locked Playwright version
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*
COPY safet ./safet
COPY README.md DESIGN.md ./
RUN uv sync --frozen --no-dev

RUN useradd -m -u 1000 safet && mkdir -p /data && chown safet /data
USER safet
# HEADLESS=false: the sign-in browser runs headed on a virtual display (xvfb-run), like the
# amazon-auto-review bot's visible browser. Filing itself never uses a browser.
ENV SAFET_DATA=/data HEADLESS=false
EXPOSE 3110
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:3110/health')" || exit 1
CMD ["xvfb-run", "-a", "safet", "worker"]
