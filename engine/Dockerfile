FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
ARG ATTUNE_EXTRAS=http,dotenv
COPY pyproject.toml ./
COPY attune_memory ./attune_memory
RUN pip install --no-cache-dir ".[${ATTUNE_EXTRAS}]" \
    && useradd -m -u 10001 attune \
    && install -d -o attune -g attune -m 0700 /data
USER attune
CMD ["attune-mcp"]
