FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
WORKDIR /srv

COPY requirements.txt .
# Headless shell only: about half the size of full Chromium, and lighter on memory.
RUN pip install --no-cache-dir -r requirements.txt
# libatomic1: needed by the Node runtime inside Playwright, missing from slim images.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*

COPY app ./app
RUN useradd --create-home agent && chown agent /srv
USER agent

EXPOSE 8000
# One worker on purpose: the scheduler lives in this process.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
