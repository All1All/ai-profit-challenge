#!/usr/bin/env python3
"""Minimal Hetzner Cloud helper for the staging deploy workflow (stdlib only).

Commands
  add-key NAME PUBKEY_FILE     register a short-lived deploy key (label apc-deploy=1)
  delete-key NAME              remove it again (always run at the end of a deploy)
  ensure-server KEY_NAME       find the staging server (label apc-role=staging) or create one;
                               prints ip=... and created=true|false (also to $GITHUB_OUTPUT)
  plan                         show which server type/location would be chosen, change nothing

Spending guard: a server is created only if its monthly list price plus the primary IPv4
is at most APC_MAX_MONTHLY_EUR (default 6.50, the amount the owner approved). Otherwise it stops.
Env: HCLOUD_TOKEN (read & write), APC_SERVER_TYPES (default cx23), APC_LOCATIONS (default fsn1,nbg1,hel1)
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "https://api.hetzner.cloud/v1"
SERVER_NAME = "apc-staging"
IPV4_MONTHLY_EUR = 0.50  # primary IPv4 list price, charged on top of the server price


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {os.environ['HCLOUD_TOKEN']}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        raise SystemExit(f"Hetzner API {method} {path} failed: {e.code} {detail}") from None


def output(**kv: str) -> None:
    for k, v in kv.items():
        print(f"{k}={v}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def find_key(name: str) -> dict | None:
    keys = call("GET", f"/ssh_keys?name={name}")["ssh_keys"]
    return keys[0] if keys else None


def add_key(name: str, pub_file: str) -> None:
    if find_key(name):
        return
    call("POST", "/ssh_keys", {"name": name, "public_key": open(pub_file).read().strip(),
                               "labels": {"apc-deploy": "1"}})


def delete_key(name: str) -> None:
    key = find_key(name)
    if key:
        call("DELETE", f"/ssh_keys/{key['id']}")


def choose() -> tuple[str, str, float]:
    budget = float(os.environ.get("APC_MAX_MONTHLY_EUR", "6.50"))
    types = [t.strip() for t in os.environ.get("APC_SERVER_TYPES", "cx23").split(",") if t.strip()]
    locations = [l.strip() for l in os.environ.get("APC_LOCATIONS", "fsn1,nbg1,hel1").split(",") if l.strip()]
    seen = []
    for name in types:
        found = call("GET", f"/server_types?name={name}")["server_types"]
        if not found:
            seen.append(f"{name}: not offered")
            continue
        st = found[0]
        prices = {p["location"]: float(p["price_monthly"]["net"]) for p in st.get("prices", [])}
        per_loc = {l.get("name"): l for l in st.get("locations", [])}
        for loc in locations:
            info = per_loc.get(loc)
            if info is None or loc not in prices:
                seen.append(f"{name}@{loc}: not offered")
                continue
            if info.get("deprecation") or info.get("available") is False:
                seen.append(f"{name}@{loc}: unavailable now")
                continue
            monthly = prices[loc] + IPV4_MONTHLY_EUR
            if monthly > budget:
                seen.append(f"{name}@{loc}: EUR {monthly:.2f}/month is over the approved EUR {budget:.2f}")
                continue
            return name, loc, monthly
    raise SystemExit("No server type fits the approved budget right now:\n  " + "\n  ".join(seen))


def ensure_server(key_name: str) -> None:
    servers = call("GET", "/servers?label_selector=apc-role=staging")["servers"]
    if servers:
        s = servers[0]
        if s["status"] == "off":
            call("POST", f"/servers/{s['id']}/actions/poweron")
        output(ip=s["public_net"]["ipv4"]["ip"], created="false", server_type=s["server_type"]["name"])
        return
    name, loc, monthly = choose()
    print(f"Creating {SERVER_NAME}: {name} in {loc}, about EUR {monthly:.2f}/month excl. VAT (billed hourly)")
    res = call("POST", "/servers", {
        "name": SERVER_NAME, "server_type": name, "location": loc, "image": "ubuntu-24.04",
        "ssh_keys": [key_name], "labels": {"apc-role": "staging"},
        "public_net": {"enable_ipv4": True, "enable_ipv6": True}, "start_after_create": True})
    sid = res["server"]["id"]
    for _ in range(60):
        s = call("GET", f"/servers/{sid}")["server"]
        if s["status"] == "running":
            output(ip=s["public_net"]["ipv4"]["ip"], created="true", server_type=name)
            return
        time.sleep(5)
    raise SystemExit("Server did not reach 'running' within 5 minutes")


def main(argv: list[str]) -> None:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "add-key":
        add_key(argv[2], argv[3])
    elif cmd == "delete-key":
        delete_key(argv[2])
    elif cmd == "ensure-server":
        ensure_server(argv[2])
    elif cmd == "plan":
        name, loc, monthly = choose()
        print(f"Would create {name} in {loc}: EUR {monthly:.2f}/month excl. VAT")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
