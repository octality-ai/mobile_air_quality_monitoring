> **Status:** the "real VPS" step below has happened - see `VPS_SETUP.md` for
> the actual runbook used (Hostinger KVM 1, Ubuntu 24.04, Caddy + Let's
> Encrypt via sslip.io, no domain purchase needed). This file's ngrok
> walkthrough is kept for local dev/testing against `receiver.py` without
> touching the VPS.

# 4G Upload POC - Receiver Setup (run this on the other PC)

Goal: give the Pi's SIM7600 modem a real internet endpoint to POST sensor
data to, so we can confirm data actually travels Pi -> LTE -> internet ->
this PC.

## 1. Install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate   # on Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## 2. Run the receiver

```bash
python3 receiver.py
```

It listens on port 5000, prints every incoming payload to the console, and
appends it to `received_data.jsonl` in this directory.

Quick local sanity check (same PC, separate terminal):

```bash
curl http://localhost:5000/health
curl -X POST http://localhost:5000/upload -H "Content-Type: application/json" -d '{"test": 1}'
```

You should see the POST logged in the receiver's console.

## 3. Expose it to the internet with ngrok

The PC is behind NAT/a router, so the Pi can't reach it directly. `ngrok`
opens an outbound tunnel and gives you a public HTTPS URL.

1. Sign up free at https://ngrok.com and grab your authtoken from the
   dashboard.
2. Install ngrok: https://ngrok.com/download (or `snap install ngrok` /
   `brew install ngrok` depending on OS).
3. One-time setup:
   ```bash
   ngrok config add-authtoken <your-token>
   ```
4. With `receiver.py` still running, in another terminal:
   ```bash
   ngrok http 5000
   ```
5. ngrok prints a "Forwarding" line like:
   ```
   Forwarding   https://abcd-1234.ngrok-free.app -> http://localhost:5000
   ```
   That `https://...ngrok-free.app` URL is what the Pi will POST to
   (endpoint: `https://abcd-1234.ngrok-free.app/upload`).

## 4. Verify from outside your network

From your phone (on cellular data, not the same WiFi) or any external
machine:

```bash
curl -X POST https://abcd-1234.ngrok-free.app/upload -H "Content-Type: application/json" -d '{"test": "from outside"}'
```

If that shows up in the receiver's console, the endpoint is ready. Give the
ngrok URL to the Pi-side upload script.

## Notes

- Free ngrok URLs change every time you restart ngrok - update the Pi's
  config each time during POC testing.
- Keep both `receiver.py` and `ngrok` running for the duration of the test.
- Once the POC is validated, this whole setup gets replaced by a real VPS
  with a fixed domain/IP - no code changes needed on the receiver side,
  just where it's hosted.
