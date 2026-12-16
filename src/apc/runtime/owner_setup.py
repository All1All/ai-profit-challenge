"""Approved requests that wait for the owner to act (D-045 follow-up, trial 2 finding: agents did not
know that an approved Etsy/Upwork request still needed the owner to open the account)."""
from __future__ import annotations

from typing import Any
from uuid import UUID

# Requests the owner carries out himself after approving (accounts, subscriptions, contracts).
OWNER_ACTION_TYPES = ("credential_access", "paid_subscription", "financial_commitment", "contract")
OWNER_SETUP_NOTE = ("Approved, but the owner sets this up himself in his own name. It is NOT ready until you are told "
                    "so; do not wait on it. Sales go through Polar (publish_product), not separate marketplace accounts.")


def awaiting_owner_setup(c, agent_id: UUID | str) -> list[dict[str, Any]]:
    """The agent's approved requests that need the owner to act (last 30 days), so it knows where they stand."""
    return c.execute("select request_type, requested_resource, decided_at from approval_requests "
                     "where agent_id=%s and status='approved' and request_type = any(%s) "
                     "and decided_at > now() - interval '30 days' order by decided_at desc limit 10",
                     (str(agent_id), list(OWNER_ACTION_TYPES))).fetchall()
