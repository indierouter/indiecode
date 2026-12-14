# indiecode Dockerfile — headless agent worker
FROM python:3.12-slim

# Tini reaps orphaned descendants of interrupted commands, including in Kubernetes.
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ripgrep \
    tini \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd -m -u 1000 indiecode

# Copy harness package + zipapp + wrappers
WORKDIR /opt/indiecode
COPY indiecode /opt/indiecode/indiecode
COPY harness.py server.py sdk.py ic /opt/indiecode/
RUN chmod +x /opt/indiecode/ic /opt/indiecode/harness.py \
    && ln -sf /opt/indiecode/ic /usr/local/bin/ic

# Create state and workspace directories
RUN mkdir -m 0700 -p /home/indiecode/.indiecode && chown -R indiecode:indiecode /home/indiecode/.indiecode
RUN mkdir -p /work && chown indiecode:indiecode /work

# The packaged service runs inside a container without the host Docker socket.
ENV PYTHONDONTWRITEBYTECODE=1 INDIECODE_SERVER_SANDBOX=process

# Switch to non-root
USER indiecode
WORKDIR /work

# Default: run server
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/opt/indiecode/server.py"]
CMD ["--host", "0.0.0.0", "--port", "8080"]
