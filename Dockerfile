# Stage 1: builder — install the package and its dependencies
FROM python:3.15-slim AS builder

WORKDIR /build

COPY pyproject.toml .
COPY src/ src/

# Install into a virtualenv so the runtime stage can copy a version-independent
# path (no hardcoded pythonX.Y/site-packages to break on base-image bumps)
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir .

# Stage 2: runtime — minimal image with only what's needed to run
FROM python:3.15-slim

WORKDIR /app

# Copy the virtualenv from builder and put it first on PATH
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy application source
COPY src/ src/

# Copy frontend static assets
COPY frontend/ frontend/

# Copy entrypoint script
COPY docker-entrypoint.py .

# Create data directory for SQLite database (volume mount target)
RUN mkdir -p /data && chmod 777 /data

EXPOSE 8080

ENTRYPOINT ["python", "docker-entrypoint.py"]
