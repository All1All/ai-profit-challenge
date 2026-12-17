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
# Optional: accept short-lived deploy keys registered in Hetzner (label apc-deploy=1).
# HCLOUD_READ_TOKEN must be a READ-ONLY project token; it is stored root:apc-keys 0640.
if [ -n "${HCLOUD_READ_TOKEN:-}" ]; then
  apt-get install -y -q jq curl
  id apc-keys >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin apc-keys
  install -d -m 755 /etc/apc
  ( umask 027; printf '%s' "$HCLOUD_READ_TOKEN" > /etc/apc/hcloud-read-token )
  chown root:apc-keys /etc/apc/hcloud-read-token
  cat > /usr/local/sbin/apc-authorized-keys <<'SH'
#!/bin/sh
# Prints deploy keys currently registered in Hetzner. Any API error -> no keys (deny).
[ "$1" = "root" ] || exit 0
curl -fsS --max-time 8 -H "Authorization: Bearer $(cat /etc/apc/hcloud-read-token)" \
  "https://api.hetzner.cloud/v1/ssh_keys?label_selector=apc-deploy%3D1" | jq -r '.ssh_keys[].public_key'
SH
  chown root:root /usr/local/sbin/apc-authorized-keys
  chmod 755 /usr/local/sbin/apc-authorized-keys
  cat > /etc/ssh/sshd_config.d/50-apc-deploy-keys.conf <<'CONF'
PermitRootLogin prohibit-password
AuthorizedKeysCommand /usr/local/sbin/apc-authorized-keys %u
AuthorizedKeysCommandUser apc-keys
CONF
  sshd -t && (systemctl reload ssh || systemctl reload sshd)
  # The key injected at creation is no longer needed once the lookup works (checked, to avoid a lockout).
  if runuser -u apc-keys -- /usr/local/sbin/apc-authorized-keys root | grep -q '^ssh-'; then
    : > /root/.ssh/authorized_keys
  else
    echo "WARNING: deploy-key lookup returned nothing; keeping /root/.ssh/authorized_keys" >&2
  fi
fi
# Proxy configs are written by the worker (uid 10010 in the platform image) and read by squid.
install -d -m 755 -o 10010 -g 10010 /var/lib/apc/proxy
install -d -m 750 /opt/apc
echo "Server ready. Next: copy the repository to /opt/apc, create deploy/server/.env, then run deploy/server/deploy.sh"
