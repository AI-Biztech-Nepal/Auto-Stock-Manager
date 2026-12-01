import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import storefront_sold  # noqa: E402


def test_only_sales_from_the_start_date():
    assert storefront_sold.sold_filter(date(2026, 11, 20)) == {"status": "sold", "sold_date": {"$gte": "2026-11-01"}}


def test_a_sold_bike_leaves_the_list_after_thirty_days():
    assert storefront_sold.sold_filter(date(2027, 3, 31))["sold_date"]["$gte"] == "2027-03-01"


def test_zero_days_hides_sold_bikes(monkeypatch):
    monkeypatch.setattr(storefront_sold, "DAYS", 0)
    assert storefront_sold.sold_filter() is None


def test_a_sold_bike_is_marked_and_its_sale_price_is_not_sent():
    out = storefront_sold.as_public({"price": 140000, "status": "available", "is_reserved": False}, {"status": "sold", "sold_date": "2026-11-28T10:00:00"})
    assert out == {"price": None, "status": "sold", "is_reserved": False, "sold_date": "2026-11-28"}


def test_an_available_bike_is_unchanged():
    fields = {"price": 95000, "status": "available", "is_reserved": False}
    assert storefront_sold.as_public(dict(fields), {"status": "available"}) == fields
