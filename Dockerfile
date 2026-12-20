# CortexForge Docker Image
# Adaptive learning system with behavioural profiling, spaced repetition, and honest feedback

FROM python:3.12-slim-bookworm

# Security: non-root user
RUN groupadd -r cortexforge && useradd -r -g cortexforge cortexforge

# Set working directory
WORKDIR /app

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy project files
COPY pyproject.toml .
COPY run.py .
COPY src/ ./src/
COPY web/ ./web/

# Install the package (stdlib-only, no external deps)
RUN pip install --no-cache-dir --break-system-packages -e .

# Copy static files and scripts
COPY scripts/ ./scripts/
COPY dist/ ./dist/
COPY docs/ ./docs/

# Set ownership
RUN chown -R cortexforge:cortexforge /app

# Switch to non-root user
USER cortexforge

# Expose port
EXPOSE 8731

# Health check
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8731/api/health')" || exit 1

# Run the server
CMD ["python3", "-m", "cortexforge.server", "--host", "0.0.0.0", "--port", "8731"]