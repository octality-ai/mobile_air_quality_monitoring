# VPS setup runbook

What was actually done to take a fresh VPS (Hostinger KVM 1, Ubuntu 24.04 LTS,
tested against IP `2.24.67.217`) from "just provisioned, root/password only"
to "hardened box running the receiver behind real HTTPS". Follow this in
order next time instead of re-deriving it.

Picking a VPS: KVM 1 (~1 vCPU/4GB RAM/50GB NVMe) is comfortably more than
this workload needs (a single Flask/gunicorn process + SQLite/JSONL) - it's
picked for headroom (a real DB, a dashboard, more devices later), not because
the receiver needs it. Ubuntu 24.04 LTS over 22.04: no specific reason beyond
"current LTS, matches the systemd-service pattern already used elsewhere in
this repo (thermal-fan-control.service)".

No domain needed to get real HTTPS: **sslip.io** (or nip.io) gives a
publicly-resolvable hostname for a bare IP - `2.24.67.217` becomes
`2-24-67-217.sslip.io`, resolves via public DNS, and Caddy can get a real
Let's Encrypt cert for it with zero extra config. Swap in a real domain later
by changing one line in the Caddyfile - no code changes anywhere else.

## 0. Get SSH key access (don't put passwords in chat)

The VPS starts with `root` + a password from the provider. Don't paste that
password into an AI chat session. Instead:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N "" -C "<something-identifying>"
```

Add the resulting `.pub` key via the provider's dashboard (if it has an
"SSH Keys" panel), or run this yourself in your own terminal so the password
prompt stays local and never appears in the AI session's transcript:

```bash
ssh-copy-id -i ~/.ssh/id_ed25519.pub root@<ip>
```

Verify: `ssh -o BatchMode=yes root@<ip> echo ok` should succeed with no prompt.

## 1. Create a non-root sudo user, verify it works, *then* lock down root

Order matters - always confirm the new user can log in **and** sudo before
touching root/password SSH access, or you can lock yourself out.

```bash
adduser --disabled-password --gecos "" octa
usermod -aG sudo octa
mkdir -p /home/octa/.ssh
cp /root/.ssh/authorized_keys /home/octa/.ssh/authorized_keys
chown -R octa:octa /home/octa/.ssh
chmod 700 /home/octa/.ssh
chmod 600 /home/octa/.ssh/authorized_keys
echo "octa ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/octa
chmod 440 /etc/sudoers.d/octa
visudo -cf /etc/sudoers.d/octa   # must print "parsed OK" before moving on
```

**Verify from a separate terminal/session before continuing:**
```bash
ssh -o BatchMode=yes octa@<ip> "whoami && sudo whoami"
```

Only once that works, disable root login and password auth. Ubuntu cloud
images ship conflicting drop-ins under `/etc/ssh/sshd_config.d/` (a
`50-cloud-init.conf` that re-enables password auth, processed *before* the
main config due to sshd's "first match wins" + Include-at-top behavior) -
don't just edit the main `sshd_config` and assume it took effect:

```bash
sudo sed -i 's/^PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
sudo sed -i 's/^PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config.d/50-cloud-init.conf
echo "PasswordAuthentication no" | sudo tee /etc/ssh/sshd_config.d/99-hardening.conf
sudo sshd -t   # syntax check
sudo systemctl restart ssh
sudo sshd -T | grep -iE '^permitrootlogin |^passwordauthentication '   # must print "no" / "no"
```

Then verify **both** directions before moving on: `octa` can still log in,
and `root` is now actually refused.

## 2. Firewall

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable
```

Re-check SSH still reaches through after enabling.

## 3. Swap (cheap insurance, VPS images usually ship with none)

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swappiness.conf
sudo sysctl --system
```

## 4. Unattended security upgrades

```bash
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -qq
sudo apt-get install -y unattended-upgrades apt-listchanges
sudo tee /etc/apt/apt.conf.d/20auto-upgrades <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
CONF
sudo systemctl enable --now unattended-upgrades
```

(The `debconf: unable to initialize frontend` warnings during non-interactive
apt installs over SSH are harmless noise - ignore them.)

## 5. Caddy (automatic HTTPS, no domain purchase needed)

```bash
sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt-get update -qq
sudo apt-get install -y caddy
```

`/etc/caddy/Caddyfile`:
```
<ip-with-dashes>.sslip.io {
	reverse_proxy 127.0.0.1:5000
}
```
e.g. `2-24-67-217.sslip.io` for IP `2.24.67.217`.

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl restart caddy
```

## 6. Deploy the receiver app

```bash
sudo mkdir -p /opt/aq-receiver && sudo chown octa:octa /opt/aq-receiver
scp server/receiver.py server/requirements.txt octa@<ip>:/opt/aq-receiver/
ssh octa@<ip>
  sudo apt-get install -y python3-venv
  cd /opt/aq-receiver
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt gunicorn
```

systemd unit `/etc/systemd/system/aq-receiver.service` (gunicorn, not Flask's
dev server - `receiver.py`'s own docstring flags the dev server as POC-only):
```ini
[Unit]
Description=Air quality data receiver (Flask/gunicorn)
After=network.target

[Service]
Type=simple
User=octa
Group=octa
WorkingDirectory=/opt/aq-receiver
ExecStart=/opt/aq-receiver/.venv/bin/gunicorn -w 2 -b 127.0.0.1:5000 receiver:app
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now aq-receiver
curl -s http://127.0.0.1:5000/health   # sanity check, from on the VPS
```

## 7. Verify end to end, from *outside* the VPS

```bash
curl -sS https://<ip-with-dashes>.sslip.io/health
curl -sS -X POST https://<ip-with-dashes>.sslip.io/upload -H "Content-Type: application/json" -d '{"test":1}'
```

Both should succeed with a real (non-self-signed) cert - no `-k` needed.
Check the cert issuer is actually Let's Encrypt if in doubt:
```bash
echo | openssl s_client -connect <ip>:443 -servername <ip-with-dashes>.sslip.io 2>/dev/null | openssl x509 -noout -issuer -dates
```

## What's still POC-level, not done here

- No auth on `/upload` - anyone who finds the URL can POST data into the log.
  Add a shared-secret header or basic auth before this is anything more than
  a personal test rig.
- No log rotation on `received_data.jsonl` / the systemd journal - fine for a
  POC, will grow unbounded over time.
- Swap to a real domain whenever convenient - one line in the Caddyfile.
