#!/usr/bin/env bash
# One-time setup of a fresh Ubuntu 24.04 server (run as root). Idempotent.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q docker.io docker-compose-v2 ufw unattended-upgrades fail2ban git
systemctl enable --now docker
# Firewall: SSH and HTTP(S) only. Agent sandboxes reach the internet only through their proxies.
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable
# SSH: keys only.
sed -i 's/^#\?PasswordAuthentication .*/PasswordAuthentication no/' /etc/ssh/sshd_config
systemctl reload ssh || systemctl reload sshd
dpkg-reconfigure -f noninteractive unattended-upgrades
install -d -m 755 /var/lib/apc/proxy
install -d -m 750 /opt/apc
echo "Server ready. Next: copy the repository to /opt/apc, create deploy/server/.env, then run deploy/server/deploy.sh"
