FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Paris

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser pyproject.toml ./
COPY --chown=appuser:appuser winamax_agent ./winamax_agent

RUN chmod -R u+rwX,go+rX /app/winamax_agent /app/pyproject.toml \
    && mkdir -p /app/data/cache \
    && chown -R appuser:appuser /app/data

USER appuser

CMD ["python", "-m", "winamax_agent.bot"]
