# runpod_now — Headless NVIDIA GPU Gaming Container (Steam + Proton + Sunshine + Ludusavi + Tailscale)
# Designed for RunPod Ephemeral Pods (Linux GPU containers) streamed to macOS & Windows Moonlight clients.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics \
    TZ=Europe/Istanbul \
    WORKSPACE_DIR=/workspace \
    STEAM_LIBRARY_DIR=/workspace/steam \
    DISPLAY=:99 \
    XDG_RUNTIME_DIR=/tmp/runtime-gamer \
    PULSE_SERVER=unix:/tmp/runtime-gamer/pulse/native \
    RUNPOD_NOW_STREAMER=sunshine

# Enable 32-bit architecture required by Steam & Proton
RUN dpkg --add-architecture i386 && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      wget \
      gnupg \
      locales \
      openssh-server \
      python3 \
      procps \
      iproute2 \
      iptables \
      dbus \
      dbus-x11 \
      pulseaudio \
      pulseaudio-utils \
      xvfb \
      xserver-xorg-video-dummy \
      x11-xserver-utils \
      x11-utils \
      xterm \
      zenity \
      openbox \
      pciutils \
      vulkan-tools \
      mesa-vulkan-drivers \
      mesa-vulkan-drivers:i386 \
      libgl1 \
      libgl1:i386 \
      libgl1-mesa-dri \
      libgl1-mesa-dri:i386 \
      libegl1 \
      libegl1:i386 \
      libgbm1 \
      libgbm1:i386 \
      libudev1:i386 \
      libasound2t64 \
      libnss3 \
      libvulkan1 \
      libvulkan1:i386 \
      libxtst6 \
      libxrandr2 \
      libxinerama1 \
      libxi6 \
      libcurl4t64 \
      fuse3 \
      libfuse2t64 \
      unzip \
      xz-utils \
      bzip2 \
      zstd \
      file \
      tar \
      gzip \
    && locale-gen en_US.UTF-8 && \
    mkdir -p /var/run/sshd && \
    sed -i 's/^#*PermitRootLogin.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config && \
    sed -i 's/^#*PubkeyAuthentication.*/PubkeyAuthentication yes/' /etc/ssh/sshd_config && \
    ssh-keygen -A && \
    rm -rf /var/lib/apt/lists/*

# Optional Tailscale support (solves NAT/UDP port randomization on RunPod when TAILSCALE_AUTHKEY is set)
RUN curl -fsSL https://tailscale.com/install.sh | sh && \
    rm -rf /var/lib/apt/lists/*

# Install Steam (official .deb) and its Valve runtime dependencies, then neutralize interactive steamdeps
RUN wget -qO /tmp/steam.deb https://repo.steampowered.com/steam/archive/precise/steam_latest.deb && \
    apt-get update && \
    (apt-get install -y --no-install-recommends /tmp/steam.deb || apt-get install -y -f --no-install-recommends) && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
      steam-libs-amd64 \
      steam-libs-i386 \
      xdg-desktop-portal \
      xdg-desktop-portal-gtk \
      fonts-liberation \
      lib32gcc-s1 && \
    printf '#!/bin/sh\nexit 0\n' > /usr/bin/steamdeps && \
    chmod +x /usr/bin/steamdeps && \
    if [ -x /usr/bin/steam ] && [ ! -e /usr/bin/steam.real ]; then \
      mv /usr/bin/steam /usr/bin/steam.real && \
      printf '#!/usr/bin/env bash\nexport STEAM_FORCE_CLIENT=scout\nSTEAM_DIR="${HOME:-/home/gamer}/.local/share/Steam"\nmkdir -p "$STEAM_DIR" 2>/dev/null || true\ntouch "$STEAM_DIR/.steam-disable-steamrt64-client" 2>/dev/null || true\nfind "$STEAM_DIR" -name "steam-runtime-check-requirements" 2>/dev/null | while IFS= read -r t; do\n  if [ -L "$t" ] || ! grep -q "runpod_now bypass" "$t" 2>/dev/null; then\n    rm -f "$t" 2>/dev/null || true\n    printf "#!/bin/sh\\n# runpod_now bypass\\nexit 0\\n" > "$t" 2>/dev/null || true\n    chmod +x "$t" 2>/dev/null || true\n  fi\ndone\nexec /usr/bin/steam.real "$@"\n' > /usr/bin/steam && \
      chmod +x /usr/bin/steam; \
    fi && \
    printf 'export STEAM_FORCE_CLIENT=scout\n' > /etc/profile.d/runpod_now_steam.sh && \
    rm -f /tmp/steam.deb && \
    rm -rf /var/lib/apt/lists/*

# Install Sunshine (Moonlight-compatible NVENC game streamer; headless-friendly on RunPod containers)
ARG SUNSHINE_VERSION=v2026.914.233613
ARG SUNSHINE_DEB=sunshine_2026.914.233613-1+ubuntu24.04_amd64.deb
RUN wget -qO /tmp/sunshine.deb \
    "https://github.com/LizardByte/Sunshine/releases/download/${SUNSHINE_VERSION}/${SUNSHINE_DEB}" && \
    apt-get update && \
    (apt-get install -y --no-install-recommends /tmp/sunshine.deb || apt-get install -y -f --no-install-recommends) && \
    rm -f /tmp/sunshine.deb && \
    rm -rf /var/lib/apt/lists/*

# Install Ludusavi (cross-platform PC game save backup/restore tool with PCGamingWiki database)
ARG LUDUSAVI_VERSION=v0.32.2
RUN wget -qO /tmp/ludusavi.tar.gz \
    "https://github.com/mtkennerly/ludusavi/releases/download/${LUDUSAVI_VERSION}/ludusavi-${LUDUSAVI_VERSION}-linux.tar.gz" && \
    tar -xzf /tmp/ludusavi.tar.gz -C /usr/local/bin && \
    chmod +x /usr/local/bin/ludusavi && \
    rm -f /tmp/ludusavi.tar.gz

# Create non-root gamer user for Steam (Steam refuses running as root) while keeping SSH root access for orchestrator
RUN useradd -m -s /bin/bash -G video,audio,render gamer && \
    mkdir -p /var/run/sshd /home/gamer/.config/sunshine /home/gamer/.config/ludusavi /workspace/steam /opt/runpod_now && \
    chown -R gamer:gamer /home/gamer /workspace/steam

# Copy remote agent package & register via .pth so non-interactive SSH sessions always resolve `runpod_now`
COPY src/runpod_now/agent /opt/runpod_now/runpod_now/agent
RUN touch /opt/runpod_now/runpod_now/__init__.py && \
    python3 -c "import site, pathlib; p=pathlib.Path(site.getsitepackages()[0])/'runpod_now.pth'; p.parent.mkdir(parents=True, exist_ok=True); p.write_text('/opt/runpod_now\n')" && \
    echo "PYTHONPATH=/opt/runpod_now" >> /etc/environment
ENV PYTHONPATH=/opt/runpod_now

# Copy container configuration & entrypoint
COPY docker/wolf/config.toml /etc/runpod_now/wolf.toml
COPY docker/sunshine/sunshine.conf /home/gamer/.config/sunshine/sunshine.conf
COPY docker/sunshine/apps.json /home/gamer/.config/sunshine/apps.json
COPY docker/ludusavi/config.yaml /home/gamer/.config/ludusavi/config.yaml
COPY docker/launch-steam.sh /usr/local/bin/launch-steam.sh
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/launch-steam.sh /usr/local/bin/entrypoint.sh && \
    chown -R gamer:gamer /home/gamer/.config/sunshine /home/gamer/.config/ludusavi

# Pre-download Ludusavi's PCGamingWiki manifest at build time so pod shutdown backups finish in ~3-5s
RUN su - gamer -c "ludusavi manifest update </dev/null" || true

# SSH (22), Moonlight/Sunshine TCP (47984, 47989, 47990, 48010) & UDP (47998-48000, 48010)
EXPOSE 22/tcp 47984/tcp 47989/tcp 47990/tcp 48010/tcp 47998/udp 47999/udp 48000/udp 48010/udp

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD pgrep -x sshd >/dev/null && pgrep -x sunshine >/dev/null || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
