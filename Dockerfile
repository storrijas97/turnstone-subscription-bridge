FROM python:3.12-slim

# Node + the official Claude Code CLI (unmodified, from npm), plus tini for clean signal handling.
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs npm ca-certificates tini \
 && npm install -g @anthropic-ai/claude-code \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir aiohttp==3.12.15

RUN useradd -m -u 1000 app && mkdir -p /data /home/app/.claude && chown app:app /data /home/app/.claude
USER app
WORKDIR /app
COPY --chown=app:app app/ /app/

# Claude Code keeps its login and settings in CLAUDE_CONFIG_DIR (a volume).
ENV PYTHONUNBUFFERED=1 HOME=/home/app CLAUDE_CONFIG_DIR=/home/app/.claude \
    SUBBRIDGE_DATA=/data DISABLE_AUTOUPDATER=1
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "/app/server.py"]
