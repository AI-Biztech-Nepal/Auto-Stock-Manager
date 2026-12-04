"""Who may set a vehicle's offered and discounted (lowest) price."""
import asyncio
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://localhost:1")
os.environ.setdefault("DB_NAME", "t")
os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret")

import server  # noqa: E402


@pytest.mark.parametrize("role,sets", [("admin", True), ("stock_supervisor", True), ("parts_supervisor", False)])
def test_who_sets_prices(monkeypatch, role, sets):
    saved = {}

    class Done(Exception):
        pass

    async def find_one(*a, **k):
        return {"id": "v1", "status": "available"}

    async def update_one(query, change):
        saved.update(change["$set"])
        raise Done  # what is saved is all this test looks at

    monkeypatch.setattr(server, "db", SimpleNamespace(vehicles=SimpleNamespace(find_one=find_one, update_one=update_one)))

    async def not_booked(*a):
        pass

    monkeypatch.setattr(server, "_assert_not_booked", not_booked)
    body = server.VehicleUpdate(selling_price=200000, minimum_selling_price=180000)
    with pytest.raises(Done):
        asyncio.run(server.update_vehicle("v1", body, {"role": role, "username": "u"}))
    assert "updated_at" in saved
    assert saved.get("minimum_selling_price") == (180000 if sets else None)
    assert saved.get("selling_price") == (200000 if sets else None)
