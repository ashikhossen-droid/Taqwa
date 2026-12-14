FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN useradd --create-home --shell /bin/bash appuser

COPY pyproject.toml ./
RUN pip install --no-cache-dir uv && uv pip install --system --no-cache .

COPY alembic.ini ./
COPY app ./app
COPY scripts ./scripts
COPY media ./media
COPY docs ./docs

RUN sed -i 's/\r$//' /app/scripts/*.sh \
    && chmod +x /app/scripts/*.sh \
    && mkdir -p /app/data /app/backups /app/logs \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

CMD ["/app/scripts/start_render.sh"]
