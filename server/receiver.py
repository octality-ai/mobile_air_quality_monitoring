#!/usr/bin/env python3
"""Minimal HTTP receiver for the 4G data-upload POC.

Runs on the other PC (not the Pi). Accepts POST requests with a JSON body
from the Pi's upload script, appends each one as a line to a local log file,
and prints it to the console so you can watch data arrive live.

Not meant for production use - no auth, no TLS termination (the tunnel
handles TLS). Good enough to prove the Pi -> LTE -> internet -> server path
works end to end.
"""
import json
from datetime import datetime, timezone

from flask import Flask, jsonify, request

app = Flask(__name__)
LOG_FILE = "received_data.jsonl"


@app.route("/health", methods=["GET"])
def health():
    return jsonify(status="ok")


@app.route("/upload", methods=["POST"])
def upload():
    payload = request.get_json(force=True, silent=True)
    if payload is None:
        return jsonify(error="expected JSON body"), 400

    record = {
        "received_at": datetime.now(timezone.utc).isoformat(),
        "remote_addr": request.remote_addr,
        "data": payload,
    }

    with open(LOG_FILE, "a") as f:
        f.write(json.dumps(record) + "\n")

    print(f"[{record['received_at']}] from {record['remote_addr']}: {payload}")

    return jsonify(status="received"), 200


if __name__ == "__main__":
    print(f"Logging incoming data to {LOG_FILE}")
    app.run(host="0.0.0.0", port=5000)
