FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
# DSA-6682-1 was published after this Python base was built.
RUN apt-get -o APT::Update::Error-Mode=any update \
    && DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends upgrade \
    && DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends install libpq5 \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libssl3t64)" ge '3.5.10-1~deb13u1' \
    && rm -rf /var/lib/apt/lists/*

FROM base AS wheels
# Compile Psycopg against the same libpq and OpenSSL used by the runtime.
RUN apt-get -o APT::Update::Error-Mode=any update \
    && DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends install gcc libc6-dev libpq-dev \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /build/requirements.txt
# The pins cover runtime packages. pip resolves source packages' isolated build tools here.
RUN python -m pip wheel --no-cache-dir --wheel-dir=/wheels -r /build/requirements.txt

FROM base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/gatehouse
COPY requirements.txt ./
# Each service starts with its dependencies already installed.
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    python -m pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt \
    && python -m pip uninstall --yes pip \
    && rm -rf /usr/local/lib/python3.12/ensurepip \
    && useradd --uid 10001 --no-create-home gatehouse
COPY app ./app
COPY db/*.sql ./db/
USER 10001:10001
# The gthread timeout monitors worker health. Slow request bodies can still occupy a thread.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--no-control-socket", "--worker-class", "gthread", "--workers", "4", "--threads", "12", "--timeout", "45", "app:create_app()"]
