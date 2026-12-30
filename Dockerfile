FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

ARG NAS_OBSERVER=0
RUN python -m pip install --no-cache-dir --upgrade pip setuptools wheel \
    && if [ "$NAS_OBSERVER" = 1 ]; then \
        python -m pip install --no-cache-dir '.[nas-observer]'; \
    else \
        python -m pip install --no-cache-dir .; \
    fi

ENTRYPOINT ["trusted-network-registry"]
CMD ["--help"]
