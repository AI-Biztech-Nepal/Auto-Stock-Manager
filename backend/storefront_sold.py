"""Recently sold bikes stay on the website for a while, marked SOLD, instead of disappearing.

STOREFRONT_SOLD_SINCE  only sales on or after this date (default 2026-11-01: the owner asked for all of November)
STOREFRONT_SOLD_DAYS   how many days a sold bike stays listed (default 30; 0 hides sold bikes again)
A sold bike is sent WITHOUT a price: recording a sale puts the real sale price on the vehicle, which is not public."""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone

SINCE = os.getenv("STOREFRONT_SOLD_SINCE", "2026-11-01")
DAYS = int(os.getenv("STOREFRONT_SOLD_DAYS", "30") or 0)


def sold_filter(today: date | None = None) -> dict | None:
    """The vehicles to add to the public list as sold, or None when sold bikes are not shown."""
    if DAYS <= 0:
        return None
    today = today or datetime.now(timezone(timedelta(hours=5, minutes=45))).date()     # the shop's own day (Nepal)
    return {"status": "sold", "sold_date": {"$gte": max(SINCE, (today - timedelta(days=DAYS)).isoformat())}}


def as_public(fields: dict, vehicle: dict) -> dict:
    """The public fields of one vehicle: a sold one says so, and carries no price."""
    if vehicle.get("status") == "sold":
        fields.update(status="sold", price=None, is_reserved=False, sold_date=str(vehicle.get("sold_date") or "")[:10] or None)
    return fields
