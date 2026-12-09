# indiecode Dockerfile — headless agent worker
FROM python:3.12-slim

# Install git (for checkpoints) and minimal tools
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ripgrep \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN useradd -m -u 1000 indiecode

# Copy harness package + zipapp + wrappers
WORKDIR /opt/indiecode
COPY indiecode /opt/indiecode/indiecode
COPY harness.py server.py sdk.py ic /opt/indiecode/
RUN chmod +x /opt/indiecode/ic /opt/indiecode/harness.py \
    && ln -sf /opt/indiecode/ic /usr/local/bin/ic

# Create state directory
RUN mkdir -p /home/indiecode/.indiecode && chown -R indiecode:indiecode /home/indiecode/.indiecode

# Switch to non-root
USER indiecode
WORKDIR /work

# Default: run server
EXPOSE 8080
ENTRYPOINT ["python3", "/opt/indiecode/server.py"]
CMD ["--host", "0.0.0.0", "--port", "8080"]
