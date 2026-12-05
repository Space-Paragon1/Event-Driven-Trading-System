# syntax=docker/dockerfile:1

# The trading command and its two dependencies, run as an unprivileged user.
# No secrets are baked in: pass them in the environment (see compose.yaml).
#
#   docker build -t event-driven-trading-system .
#   docker run --rm event-driven-trading-system --bars 500 --no-db

ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS build
WORKDIR /src
RUN python -m venv /opt/venv
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN /opt/venv/bin/pip install --no-cache-dir .

FROM python:${PYTHON_VERSION}-slim
LABEL org.opencontainers.image.title="event-driven-trading-system" \
      org.opencontainers.image.description="Event-driven backtesting and Alpaca paper trading" \
      org.opencontainers.image.source="https://github.com/Space-Paragon1/Event-Driven-Trading-System" \
      org.opencontainers.image.licenses="MIT"
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
# /data holds the run store, the heartbeat file and the kill switch. A named
# volume mounted there starts out owned by this user, so it can write there.
RUN useradd --system --uid 10001 --user-group --home-dir /data --create-home trader
COPY --from=build /opt/venv /opt/venv
USER trader
WORKDIR /data
ENTRYPOINT ["trading"]
CMD ["--help"]
