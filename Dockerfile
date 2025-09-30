# stage 1: build wheels (faster cold-starts; add libs you want available)
FROM python:3.12-slim AS builder
RUN apt-get update && apt-get install -y --no-install-recommends build-essential
WORKDIR /install
# Add commonly useful libs here; keep small. (No network at runtime)
# Pin to keep reproducible.
RUN python -m pip install --upgrade pip \
    && pip wheel --no-cache-dir --wheel-dir=/wheels \
    pandas==2.2.2 numpy==2.0.2 pyarrow==16.1.0

# stage 2: runtime
FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links=/wheels /wheels/* \
    && rm -rf /wheels \
    && useradd --create-home --shell /usr/sbin/nologin appuser
USER appuser
WORKDIR /work
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["/usr/bin/tini","--","python"]
