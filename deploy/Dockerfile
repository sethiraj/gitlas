# Gitlas server image: one image, two roles (api, worker), chosen by the command.
# Build from the repository root:  docker compose -f deploy/docker-compose.yml build
# Slim by default. Behind a proxy that blocks Debian package downloads, build on the full
# image instead, which already ships git:  GITLAS_BASE_IMAGE=python:3.12
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}

# git is required: the worker clones, and the core reads history with git plumbing.
RUN if ! command -v git >/dev/null; then \
      apt-get -o Acquire::Retries=5 update \
      && apt-get -o Acquire::Retries=5 install -y --no-install-recommends git ca-certificates \
      && rm -rf /var/lib/apt/lists/*; \
    fi

# Optional: a corporate root CA for TLS-intercepting proxies, mounted at build time:
#   docker compose build --build-arg EXTRA_CA_CERT="$(cat corp-root.pem)"
ARG EXTRA_CA_CERT=""
RUN if [ -n "$EXTRA_CA_CERT" ]; then \
      printf '%s\n' "$EXTRA_CA_CERT" > /usr/local/share/ca-certificates/extra.crt \
      && update-ca-certificates; \
    fi
ENV PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[server,mcp,tokens]"

# Token counting needs its encoding file; fetch it now so a locked-down runtime with
# no general egress never has to.
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

RUN useradd --uid 10001 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin gitlas \
 && mkdir -p /data && chown gitlas:gitlas /data
USER gitlas

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GITLAS_HOME=/data/vault \
    GITLAS_CHECKOUTS=/data/checkouts

ENTRYPOINT ["gitlas-server"]
CMD ["api", "--host", "0.0.0.0", "--port", "8000"]
