"""Spending guard of scripts/hcloud.py (no network: the API call is replaced)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("hcloud", Path(__file__).parents[1] / "scripts" / "hcloud.py")
hcloud = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hcloud)


def fake_types(table):
    def call(method, path, body=None):
        name = path.split("name=")[1]
        if name not in table:
            return {"server_types": []}
        locs, price = table[name]
        return {"server_types": [{
            "name": name,
            "prices": [{"location": l, "price_monthly": {"net": str(price), "gross": "0"}} for l in locs],
            "locations": [{"name": l, "available": avail, "deprecation": None} for l, avail in locs.items()]}]}
    return call


def test_picks_cheapest_available_within_budget(monkeypatch):
    monkeypatch.setattr(hcloud, "call", fake_types({"cx23": ({"fsn1": False, "nbg1": True}, 5.49)}))
    monkeypatch.setenv("APC_SERVER_TYPES", "cx23")
    monkeypatch.setenv("APC_LOCATIONS", "fsn1,nbg1")
    name, loc, monthly = hcloud.choose()
    assert (name, loc) == ("cx23", "nbg1") and monthly == pytest.approx(5.99)


def test_refuses_anything_over_the_approved_budget(monkeypatch):
    monkeypatch.setattr(hcloud, "call", fake_types({"cx23": ({"fsn1": False}, 5.49), "cpx22": ({"fsn1": True}, 19.49)}))
    monkeypatch.setenv("APC_SERVER_TYPES", "cx23,cpx22")
    monkeypatch.setenv("APC_LOCATIONS", "fsn1")
    monkeypatch.setenv("APC_MAX_MONTHLY_EUR", "6.50")
    with pytest.raises(SystemExit, match="over the approved"):
        hcloud.choose()
