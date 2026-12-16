"""Live sandbox check of the Polar client (see .github/workflows/polar-check.yml).

Always uses the Polar sandbox, whatever POLAR_ENVIRONMENT says, so it can never list a real
product or take real money. The token is read from the environment and never printed.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

from apc.payments.polar import PolarClient, PolarError, UploadFile


def main() -> int:
    token = os.environ.get("POLAR_ACCESS_TOKEN")
    if not token:
        print("POLAR_ACCESS_TOKEN is not set: the owner has not added it yet.")
        return 1
    client = PolarClient(token, "sandbox")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    body = f"AI Profit Challenge sandbox check {stamp}\n".encode()
    try:
        res = client.publish_digital_product(
            name=f"APC sandbox check {stamp}",
            description="Automated platform check in the Polar sandbox. Not for sale.",
            price_cents=100, files=[UploadFile("check.txt", "text/plain", body)],
            metadata={"apc_check": "true"})
        print(f"OK: product {res['product_id']} created, checkout link {res['checkout_url']}")
        client._req("PATCH", f"/v1/products/{res['product_id']}", {"is_archived": True})
        print("OK: product archived again")
    except PolarError as e:
        print(f"FAILED: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
