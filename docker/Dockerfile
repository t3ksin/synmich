FROM python:3.12-slim

LABEL org.opencontainers.image.title="synmich"
LABEL org.opencontainers.image.description="Synology Photos & Google Takeout → Immich migration tool with Web UI"
LABEL org.opencontainers.image.source="https://github.com/t3ksin/synmich"
LABEL org.opencontainers.image.licenses="MIT"

WORKDIR /app

COPY pyproject.toml README.md ./
COPY synmich ./synmich

RUN pip install --no-cache-dir ".[web]"

# Volumes for config/SQLite checkpoints, local backups, and Google Takeout archives
VOLUME ["/config", "/data", "/takeout"]
ENV XDG_CONFIG_HOME=/config

EXPOSE 8080

WORKDIR /data

ENTRYPOINT ["synmich"]
CMD ["web", "--host", "0.0.0.0", "--port", "8080", "--no-browser"]
