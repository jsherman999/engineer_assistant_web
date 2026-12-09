#!/usr/bin/env bash
# Installs Engineer Assistant as a systemd *user* service, so it starts at boot and restarts
# if it crashes. No root needed: the unit lives in your own ~/.config/systemd/user.
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir"
cat > "$unit_dir/engineer-assistant.service" <<UNIT
[Unit]
Description=Engineer Assistant (web)
After=network-online.target

[Service]
WorkingDirectory=$repo
ExecStart=$repo/run.sh
Environment=EA_PORT=${EA_PORT:-8080}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now engineer-assistant.service
# "Lingering" keeps your user services running when you are not logged in.
loginctl enable-linger "$USER" 2>/dev/null || echo "Could not enable lingering; run: sudo loginctl enable-linger $USER"
systemctl --user --no-pager status engineer-assistant.service | head -5
