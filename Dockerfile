# Bongo Matrix in a container, for a Raspberry Pi with the panel attached (README > Quick start > Way 2).
# Build it on the Pi (64-bit Raspberry Pi OS, Bookworm or newer): docker compose up -d --build

# Stage 1: build the panel driver's Python wheel. The compilers stay in this stage and do not reach the final image.
# The driver is hzeller/rpi-rgb-led-matrix, a separate program under the GPL-2.0 licence that is not part of this
# repository (see the README's licence note). Its Python package is built with cmake and needs Python 3.11 or newer.
FROM python:3.13-slim-bookworm AS driver
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential cmake git \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 https://github.com/hzeller/rpi-rgb-led-matrix /tmp/rgbmatrix \
 && pip wheel --no-cache-dir --wheel-dir /wheels /tmp/rgbmatrix

# Stage 2: the running image.
FROM python:3.13-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
COPY --from=driver /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# Settings, uploads and pairings live here: keep it on the host (see docker-compose.yml).
VOLUME /app/data
# Documentation only: with host networking the dashboard is on the Pi's port 5000 (port 80 redirects to it).
EXPOSE 5000 80
CMD ["python", "-m", "bongo", "run"]
