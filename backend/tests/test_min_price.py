"""Nobody sells or books below a vehicle's minimum price.
Run from backend/:  python -m pytest tests/test_min_price.py
"""
import os

os.environ.setdefault("JWT_SECRET", "unit-test-secret-not-the-default-xxxxxxxx")
for _k in ("MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD", "DB_NAME"):
    os.environ.setdefault(_k, "unused-no-connection-is-made")
os.environ.setdefault("DB_BACKEND", "mysql")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import server  # noqa: E402


@pytest.mark.parametrize("price", [165000, 200000, None])
def test_at_or_above_the_minimum_is_allowed(price):
    server._check_min_price({"minimum_selling_price": 165000}, price)


def test_below_the_minimum_is_refused():
    with pytest.raises(HTTPException) as e:
        server._check_min_price({"minimum_selling_price": 165000}, 164999)
    assert e.value.status_code == 400 and "165,000" in e.value.detail


@pytest.mark.parametrize("vehicle", [{}, {"minimum_selling_price": None}, {"minimum_selling_price": 0}])
def test_a_vehicle_without_a_minimum_has_no_floor(vehicle):
    server._check_min_price(vehicle, 1)


# The sale itself, against the in-memory database test_finance_rent.py uses
import asyncio  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_finance_rent import _DB  # noqa: E402

ADMIN = {"username": "boss", "role": "admin"}


@pytest.fixture
def db(monkeypatch):
    fake = _DB()
    fake.vehicles.rows.append({"id": "v1", "status": "available", "selling_price": 180000, "minimum_selling_price": 165000})

    async def nothing(*a, **k):
        return None

    async def empty(*a, **k):
        return {}
    monkeypatch.setattr(server, "db", fake)
    for name in ("_sale_to_finance", "_exchange_vehicle_for_sale", "_strip_job_card_extra_expenses", "_notify_storefront"):
        monkeypatch.setattr(server, name, nothing)
    monkeypatch.setattr(server.crm, "seller_for_sale", empty)
    monkeypatch.setattr(server.crm, "lead_for_sale", empty)

    async def no_exchange(*a, **k):
        return None, False
    monkeypatch.setattr(server, "_exchange_entry", no_exchange)
    return fake


def sell(price):
    return asyncio.run(server.create_sale(server.SaleCreate(vehicle_id="v1", sale_price=price), ADMIN))


def test_a_sale_below_the_minimum_is_refused_even_for_an_admin_and_changes_nothing(db):
    with pytest.raises(HTTPException):
        sell(160000)
    assert db.sales.rows == [] and db.vehicles.rows[0]["status"] == "available"


def test_a_discounted_sale_keeps_the_maximum_price_and_deleting_it_puts_it_back(db):
    sale = sell(170000)
    assert (sale["list_price"], sale["sale_price"]) == (180000, 170000)
    assert db.vehicles.rows[0]["selling_price"] == 170000
    asyncio.run(server.delete_sale(sale["id"], ADMIN))
    assert (db.vehicles.rows[0]["status"], db.vehicles.rows[0]["selling_price"]) == ("available", 180000)


def test_a_booking_below_the_minimum_is_refused(db):
    db.customers.rows.append({"id": "c1"})
    body = server.BookingCreate(vehicle_id="v1", customer_id="c1", agreed_price=100000)
    with pytest.raises(HTTPException):
        asyncio.run(server.create_booking(body, ADMIN))
    assert db.bookings.rows == []
