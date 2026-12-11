# syntax=docker/dockerfile:1
FROM python:3.12.10-slim AS runtime

LABEL org.opencontainers.image.title="energisa-download-faturas" \
      org.opencontainers.image.source="https://github.com/anniebf/ocr_conta_energia"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/Cuiaba \
    FATURAS_DIR=/app/faturas \
    LOG_DIR=/app/logs

WORKDIR /app

# tzdata: para os logs e a regra do "dia 10" usarem o horário de Cuiabá
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean && \
    apt-get update && apt-get install -y --no-install-recommends tzdata

RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,source=requirements.txt,target=requirements.txt \
    pip install -r requirements.txt

RUN groupadd --system --gid 1001 app && \
    useradd --system --uid 1001 --gid 1001 --no-create-home app && \
    mkdir -p /app/faturas /app/logs && chown 1001:1001 /app/faturas /app/logs

COPY --chown=1001:1001 baixar_faturas.py email_uc.py ./

USER 1001:1001

ENTRYPOINT ["python", "baixar_faturas.py"]
