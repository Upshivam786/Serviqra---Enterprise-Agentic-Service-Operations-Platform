# The web app. Node.js is only here and not in the image that runs.
FROM node:22-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts
COPY frontend .
RUN npm run build

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY alembic.ini .
COPY migrations migrations
COPY data data
COPY app app
COPY --from=web /web/dist web
ENV WEB_DIR=/srv/web

RUN useradd --system --no-create-home serviqra
USER serviqra

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=8s --start-period=15s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=7)"]
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
