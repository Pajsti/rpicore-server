#!/usr/bin/env bash
# Sets up rpicore to run as root at boot (before login)
# Run this once after install.sh

set -e
CURRENT_USER=$USER
CURRENT_HOME=$HOME
SERVICE=/etc/systemd/system/rpicore.service

echo "Setting up rpicore as root system service..."

sudo tee "$SERVICE" > /dev/null << UNIT
[Unit]
Description=rpicore home server
After=network-online.target bluetooth.target sound.target
Wants=network-online.target bluetooth.target

[Service]
Type=simple
User=root
Environment=HOME=${CURRENT_HOME}
Environment=RPICORE_USER=${CURRENT_USER}
WorkingDirectory=${CURRENT_HOME}/rpicore

ExecStart=/usr/local/bin/rpicore serve
# SIGTERM only to rpicore itself: it stops its ffmpeg, Spotify and Bluetooth helpers in order
KillMode=mixed
TimeoutStopSec=40
Restart=on-failure
RestartSec=10s
TimeoutStartSec=30
MemoryMax=160M
CPUQuota=70%
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable rpicore
sudo systemctl start rpicore

echo ""
echo "  ✔ rpicore service installed"
echo "  ✔ Will start automatically at boot (before login)"
echo "  ✔ Running as root (full hardware access)"
echo ""
echo "  Check status: sudo systemctl status rpicore"
echo "  Live logs:    sudo journalctl -u rpicore -f"
echo "  Stop:         sudo systemctl stop rpicore"
echo ""
