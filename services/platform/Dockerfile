# Stage 1: build the React dashboard (Node only exists at build time:
# the target machine needs nothing but Docker).
FROM node:20.18.1-alpine AS frontend
WORKDIR /src
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# Stage 2: FastAPI backend + MQTT ingestion, serving the built dashboard
FROM python:3.12-slim-bookworm
WORKDIR /app
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/app/ /app/app/
COPY --from=frontend /src/dist /app/static
RUN useradd --system --uid 10001 platform
USER platform
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
