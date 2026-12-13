"""Phase 6: dashboard sign-in through Supabase Auth access tokens."""
import time
import uuid

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from apc.api.app import TokenAuth, create_app
from apc.api.auth import SupabaseAuth

ISSUER = "https://example-ref.supabase.co/auth/v1"
KEY = ec.generate_private_key(ec.SECP256R1())
OTHER_KEY = ec.generate_private_key(ec.SECP256R1())


def token(sub, *, key=KEY, iss=ISSUER, aud="authenticated", role="authenticated", exp_in=3600):
    now = int(time.time())
    claims = {"sub": str(sub), "iss": iss, "aud": aud, "role": role, "iat": now, "exp": now + exp_in}
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "test"})


def link(db, principal, auth_user):
    with db.session(db.system_principal()) as c:
        c.execute("select link_auth_user(%s,%s)", (principal, str(auth_user)))


@pytest.fixture()
def client(database):
    sb = SupabaseAuth(database, ISSUER, lambda _tok: KEY.public_key())
    return TestClient(create_app(database, TokenAuth({}), None, sb))


def test_owner_signs_in_and_reads_overview(client, database, seeded):
    user = uuid.uuid4()
    link(database, seeded.owner_principal, user)
    h = {"Authorization": f"Bearer {token(user)}"}
    me = client.get("/v1/me", headers=h)
    assert me.status_code == 200
    assert set(me.json()["roles"]) == {"owner", "financial_controller"}
    ov = client.get("/v1/overview", headers=h).json()
    assert sorted(a["code"] for a in ov["agents"]) == ["A", "B", "C"]


@pytest.mark.parametrize("bad", [
    {"key": OTHER_KEY},                       # forged signature
    {"iss": "https://evil.supabase.co/auth/v1"},
    {"aud": "anon"},
    {"role": "anon"},
    {"exp_in": -10},                          # expired
])
def test_invalid_tokens_are_rejected(client, database, seeded, bad):
    user = uuid.uuid4()
    link(database, seeded.owner_principal, user)
    r = client.get("/v1/me", headers={"Authorization": f"Bearer {token(user, **bad)}"})
    assert r.status_code == 401


def test_unlinked_user_gets_nothing(client):
    r = client.get("/v1/overview", headers={"Authorization": f"Bearer {token(uuid.uuid4())}"})
    assert r.status_code == 401


def test_linking_rules(database, seeded):
    user = uuid.uuid4()
    link(database, seeded.owner_principal, user)
    link(database, seeded.owner_principal, user)            # idempotent
    with pytest.raises(psycopg.errors.CheckViolation):
        link(database, seeded.owner_principal, uuid.uuid4())  # cannot be re-pointed
    with pytest.raises(psycopg.errors.CheckViolation):
        link(database, seeded.agent_principals["A"], uuid.uuid4())  # agents never sign in
    # Only the system principal may link or resolve identities.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with database.session(seeded.owner_principal) as c:
            c.execute("select link_auth_user(%s,%s)", (seeded.owner_principal, str(uuid.uuid4())))
    with database.session(seeded.owner_principal) as c:
        assert c.execute("select principal_for_auth_user(%s) as id", (str(user),)).fetchone()["id"] is None
