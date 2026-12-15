"""Spend tracking: CSV parsing, cup prices, analysis, and routes."""

import io

import pytest

from conftest import login
from services.spend_analysis import (
    analyze_purchases, average_spend_per_shop, load_purchases, load_spend,
)
from services.spend_import import (
    import_purchases, parse_cup_price, parse_purchase_csv, price_per_unit, product_url,
)

WOOLIES_CSV = """date,basket_id,channel,product_name,quantity,unit_price,cup_price,stockcode
2026-08-24,b1,online,"Beef Mince 500g",2,8.00,"$16.00 / 1KG",1
2026-08-24,b1,online,"Bananas",6,0.50,"$0.50 / 1EA",2
2026-09-07,b2,instore,"Beef Mince 500g",1,8.50,"$17.00 / 1KG",1
2026-09-07,b2,instore,"Milk 2L",1,3.10,"$1.55 / 1L",3
"""


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("$1.51 / 100G", (1.51, 100.0, "g")),
    ("$16.00 / 1KG", (16.0, 1.0, "kg")),
    ("$0.50 / 1EA", (0.5, 1.0, "each")),
    ("$3.20 / 1L", (3.2, 1.0, "L")),
    ("$0.44 / 100ML", (0.44, 100.0, "mL")),
    ("$0.10 / 1 sheets", None),
    ("", None),
    (None, None),
])
def test_parse_cup_price(text, expected):
    assert parse_cup_price(text) == expected


def test_price_per_unit_converts_cup_price():
    assert price_per_unit("$1.51 / 100G", 5.0, "kg") == pytest.approx(15.1)
    assert price_per_unit("$1.51 / 100G", 5.0, "g") == pytest.approx(0.0151)
    assert price_per_unit("$1.55 / 1L", 3.1, "mL") == pytest.approx(0.00155)


def test_price_per_unit_falls_back_to_pack_price_for_count_units():
    assert price_per_unit(None, 4.5, "pack") == 4.5
    assert price_per_unit("$16.00 / 1KG", 8.0, "each") == 8.0
    assert price_per_unit(None, 4.5, "kg") is None  # can't guess a weight price


def test_product_url():
    assert product_url("Woolworths", "55613") == "https://www.woolworths.com.au/shop/productdetails/55613"
    assert product_url("woolworths", 3408) == "https://www.woolworths.com.au/shop/productdetails/3408"
    assert product_url("Coles", "55613") is None
    assert product_url("Woolworths", "") is None
    assert product_url("Woolworths", "abc") is None


def test_parse_purchase_csv():
    rows, errors = parse_purchase_csv(WOOLIES_CSV)
    assert errors == []
    assert len(rows) == 4
    assert rows[0]["line_total"] == 16.0
    assert rows[0]["order_date"] == "2026-08-24"


def test_parse_purchase_csv_minimal_columns_and_bad_rows():
    text = "date,product_name,quantity,line_total\n01/09/2026,Eggs,1,6.5\nnot-a-date,Bread,1,3\n2026-09-01,Gone,1,null\n"
    rows, errors = parse_purchase_csv(text, store="Aldi")
    assert len(rows) == 1
    assert rows[0]["order_date"] == "2026-09-01"
    assert rows[0]["basket_id"] == "Aldi-2026-09-01"
    assert len(errors) == 2
    assert "Line 3" in errors[0]
    assert errors[1].startswith("1 line(s) had no price")


def test_parse_purchase_csv_missing_columns():
    rows, errors = parse_purchase_csv("date,name\n2026-01-01,x\n")
    assert rows == []
    assert "missing required column" in errors[0]


def test_import_is_idempotent(db):
    rows, _ = parse_purchase_csv(WOOLIES_CSV)
    assert import_purchases(db, rows) == (4, 0)
    assert import_purchases(db, rows) == (0, 4)
    assert db.execute("SELECT COUNT(*) FROM purchases").fetchone()[0] == 4


def test_import_inherits_existing_product_link(db):
    db.execute("INSERT INTO ingredients (id, name, category, unit) VALUES (7, 'Mince', 'meat', 'kg')")
    rows, _ = parse_purchase_csv(WOOLIES_CSV)
    import_purchases(db, rows[:1])
    db.execute("UPDATE purchases SET ingredient_id = 7")
    import_purchases(db, rows[2:3])  # a later purchase of the same product
    linked = db.execute("SELECT COUNT(*) FROM purchases WHERE ingredient_id = 7").fetchone()[0]
    assert linked == 2


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def test_analyze_purchases_empty():
    assert analyze_purchases([]) is None


def test_analyze_purchases_stats():
    rows, _ = parse_purchase_csv(WOOLIES_CSV)
    stats = analyze_purchases(rows)
    assert stats["total_spend"] == pytest.approx(16 + 3 + 8.5 + 3.1)
    assert stats["total_shops"] == 2
    assert stats["avg_spend_per_shop"] == pytest.approx(30.6 / 2)
    assert stats["avg_days_between_shops"] == 14
    assert stats["monthly_spend"] == [("2026-08", 19.0), ("2026-09", 11.6)]
    top = stats["top_by_frequency"][0]
    assert top["product_name"] == "Beef Mince 500g"
    assert top["orders"] == 2
    assert stats["top_by_spend"][0]["total_spend"] == 24.5


def test_store_spend_splits_by_store():
    rows = [
        {"order_date": "2026-09-01", "basket_id": "a", "store": "Woolworths",
         "product_name": "Milk", "quantity": 1, "line_total": 10.0},
        {"order_date": "2026-09-02", "basket_id": "b", "store": "Coles",
         "product_name": "Bread", "quantity": 1, "line_total": 30.0},
    ]
    stats = analyze_purchases(rows)
    assert [(s["store"], s["total"], s["share"]) for s in stats["store_spend"]] == [
        ("Coles", 30.0, 75), ("Woolworths", 10.0, 25),
    ]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _upload(client, text=WOOLIES_CSV):
    return client.post("/spend/import", data={"file": (io.BytesIO(text.encode()), "orders.csv"), "store": "Woolworths"},
                       content_type="multipart/form-data", follow_redirects=True)


def test_spend_dashboard_empty(client):
    login(client)
    resp = client.get("/spend")
    assert resp.status_code == 200
    assert b"No purchase history yet" in resp.data


def test_upload_and_dashboard(client, db):
    login(client)
    resp = _upload(client)
    assert b"Imported 4 purchase lines" in resp.data
    assert b"Beef Mince 500g" in resp.data
    assert b"$30.60" in resp.data
    # Beginner-facing charts are rendered and explained.
    assert b"monthlyChart" in resp.data
    assert b"productChart" in resp.data
    assert b"How to read this" in resp.data
    assert b"gv:themechange" in resp.data
    for rng in ("3m", "6m", "12m", "all", "bogus"):
        assert client.get(f"/spend?range={rng}").status_code == 200


def test_spend_chart_includes_budget_line_when_set(client, db):
    login(client)
    _upload(client)
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('monthly_budget', '100')")
    db.commit()
    resp = client.get("/spend")
    assert b"Monthly target" in resp.data


def test_spend_dashboard_splits_spend_by_store(client, db):
    login(client)
    _upload(client)
    client.post("/spend/import", data={
        "file": (io.BytesIO(WOOLIES_CSV.encode()), "coles.csv"),
        "store": "Coles",
    }, content_type="multipart/form-data", follow_redirects=True)
    resp = client.get("/spend")
    assert b"storeChart" in resp.data
    assert b"Where your money goes" in resp.data


def test_link_product_updates_ingredient_price(client, db):
    login(client)
    _upload(client)
    db.execute("INSERT INTO ingredients (id, name, category, unit, price) VALUES (1, 'Mince', 'meat', 'kg', 10)")
    db.commit()
    resp = client.post("/spend/products/link", data={"product_name": "Beef Mince 500g", "ingredient_id": "1", "update_price": "1"},
                       follow_redirects=True)
    assert db.execute("SELECT price FROM ingredients WHERE id = 1").fetchone()[0] == pytest.approx(17.0)
    assert b"$10.00" in resp.data and b"$17.00" in resp.data  # overwrite states old and new (C4)
    assert db.execute("SELECT COUNT(*) FROM purchases WHERE ingredient_id = 1").fetchone()[0] == 2
    # Category spend now shows the linked category
    assert b"Meat &amp; Seafood" in client.get("/spend?range=all").data


def test_link_product_create_new_ingredient(client, db):
    login(client)
    _upload(client)
    client.post("/spend/products/link", data={"product_name": "Milk 2L", "ingredient_id": "new"})
    ing = db.execute("SELECT * FROM ingredients WHERE name = 'Milk 2L'").fetchone()
    assert ing["unit"] == "L"
    assert ing["price"] == pytest.approx(1.55)
    assert ing["url"] == "https://www.woolworths.com.au/shop/productdetails/3"


def test_products_page_filters(client, db):
    login(client)
    _upload(client)
    resp = client.get("/spend/products?q=milk")
    assert b"Milk 2L" in resp.data and b"Bananas" not in resp.data


def test_spend_range_and_link_context(client, db):
    """Dashboard states the range anchor; linked icons open products (C4)."""
    login(client)
    _upload(client)
    assert b"ending" in client.get("/").data
    db.execute("INSERT INTO ingredients (id, name, category, unit) VALUES (1, 'Mince', 'meat', 'kg')")
    db.commit()
    client.post("/spend/products/link", data={"product_name": "Beef Mince 500g", "ingredient_id": "1"})
    assert b"Open linked products for Beef Mince 500g" in client.get("/spend?range=all").data


def test_link_batch_saves_many_at_once(client, db):
    """One batch request links several products (C3)."""
    login(client)
    _upload(client)
    db.execute("INSERT INTO ingredients (id, name, category, unit, price) VALUES (1, 'Mince', 'meat', 'kg', 10)")
    db.execute("INSERT INTO ingredients (id, name, category, unit, price) VALUES (2, 'Dairy', 'dairy', 'L', 1)")
    db.commit()
    resp = client.post("/spend/products/link-batch", data={
        "product_name": ["Beef Mince 500g", "Milk 2L"],
        "ingredient_id": ["1", "2"],
        "update_price": ["1"],
        "new_category": "other",
    }, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Saved links for 2 products" in resp.data
    assert b"1 price updated" in resp.data
    assert db.execute("SELECT COUNT(*) FROM purchases WHERE ingredient_id IN (1, 2)").fetchone()[0] == 3


def test_link_batch_new_uses_chosen_category(client, db):
    """Batch-created ingredients land in the chosen category (C3)."""
    login(client)
    _upload(client)
    client.post("/spend/products/link-batch", data={
        "product_name": ["Milk 2L"],
        "ingredient_id": ["new"],
        "new_category": "dairy",
    }, follow_redirects=True)
    ing = db.execute("SELECT * FROM ingredients WHERE name = 'Milk 2L'").fetchone()
    assert ing["category"] == "dairy"


def test_products_pagination_clamps(client, db):
    """Out-of-range pages clamp to the last page (C3)."""
    login(client)
    _upload(client)
    resp = client.get("/spend/products?page=9")
    assert resp.status_code == 200
    assert b"(page 1 of 1)" in resp.data
    assert b"Save all links" in resp.data


def test_dashboard_and_shopping_list_show_spend(client, db):
    login(client)
    _upload(client)
    assert b"Recent spend" in client.get("/").data
    assert b"Your average shop" in client.get("/shopping-list").data


def test_cli_import(app, tmp_path):
    csv_path = tmp_path / "orders.csv"
    csv_path.write_text(WOOLIES_CSV, encoding="utf-8")
    result = app.test_cli_runner().invoke(args=["import-purchases", str(csv_path)])
    assert "Imported 4 lines" in result.output


def test_analyze_purchases_skips_bad_dates():
    rows = [
        {"order_date": "2026-09-07", "basket_id": "b1", "store": "Woolworths",
         "product_name": "Milk", "quantity": 1, "line_total": 3.0},
        {"order_date": "not-a-date", "basket_id": "b2", "store": "Woolworths",
         "product_name": "Bad", "quantity": 1, "line_total": 99.0},
    ]
    stats = analyze_purchases(rows)
    assert stats["total_spend"] == 3.0
    assert stats["total_shops"] == 1


def test_analyze_purchases_all_bad_dates_returns_none():
    rows = [
        {"order_date": "bad", "basket_id": "b1", "store": "Woolworths",
         "product_name": "Bad", "quantity": 1, "line_total": 5.0},
    ]
    assert analyze_purchases(rows) is None


# ---------------------------------------------------------------------------
# Each shop counts once
# ---------------------------------------------------------------------------

def _line(day, basket, name, total, **extra):
    return {"order_date": day, "basket_id": basket, "store": "Woolworths", "product_name": name,
            "quantity": 1, "line_total": total, "origin": "ui", **extra}


def _bank(day, txn, total, store="Woolworths", value_date=True):
    name = f"{store} Online, Card xx2287" + (", Value date: 01/01/2026" if value_date else "")
    return {"order_date": day, "basket_id": f"bs:{txn}", "store": store, "product_name": name,
            "quantity": 1, "line_total": total, "origin": "banksync"}


def test_invoice_and_its_bank_payment_count_once():
    stats = analyze_purchases([
        _line("2026-03-02", "1_1", "Milk", 30.0), _line("2026-03-02", "1_1", "Eggs", 20.0),
        _bank("2026-03-04", "a", 55.0),
    ])
    assert stats["total_spend"] == 55.0
    assert stats["total_shops"] == 1
    assert stats["monthly_spend"] == [("2026-03", 55.0)]
    assert stats["total_items"] == 2
    assert [p["product_name"] for p in stats["top_by_spend"]] == ["Milk", "Eggs"]


def test_invoices_outside_bank_coverage_still_count():
    stats = analyze_purchases([
        _line("2023-05-01", "1_1", "Milk", 10.0),
        _bank("2026-03-04", "a", 55.0),
        _line("2026-03-20", "1_9", "Eggs", 7.0),  # newer than the last bank sync
    ])
    assert stats["total_spend"] == 72.0
    assert stats["total_shops"] == 3


def test_invoice_just_before_first_bank_row_is_that_payment():
    stats = analyze_purchases([_line("2026-03-02", "1_1", "Milk", 50.0), _bank("2026-03-04", "a", 51.0)])
    assert stats["total_spend"] == 51.0


def _receipt(day, basket, name, total, store="ALDI"):
    return _line(day, basket, name, total, store=store, channel="instore")


def test_instore_receipt_with_matching_bank_payment_counts_once():
    stats = analyze_purchases([
        _bank("2026-10-01", "a", 9.0, store="ALDI"),
        _receipt("2026-10-27", "aldi-1", "Milk", 30.0), _receipt("2026-10-27", "aldi-1", "Bread", 24.87),
        _bank("2026-10-27", "b", 54.87, store="ALDI"),
        _bank("2026-11-30", "c", 9.0, store="ALDI"),
    ])
    assert stats["total_spend"] == 72.87
    assert stats["total_items"] == 2


def test_instore_receipt_the_bank_never_saw_still_counts():
    # Inside bank coverage, but no payment for its total: cash or an unsynced card.
    stats = analyze_purchases([
        _bank("2026-10-01", "a", 9.0, store="ALDI"),
        _receipt("2026-10-11", "aldi-1", "Milk", 23.74),
        _bank("2026-10-14", "b", 29.18, store="ALDI"),
    ])
    assert stats["total_spend"] == 61.92


def test_one_bank_payment_matches_one_receipt():
    stats = analyze_purchases([
        _bank("2026-10-01", "a", 9.0, store="ALDI"),
        _receipt("2026-10-11", "aldi-1", "Milk", 5.0), _receipt("2026-10-11", "aldi-2", "Milk", 5.0),
        _bank("2026-10-11", "b", 5.0, store="ALDI"),
    ])
    assert stats["total_spend"] == 19.0


def test_online_invoice_inside_coverage_never_counts_without_a_match():
    # Delivery fees and refunds mean online totals rarely equal the charge.
    stats = analyze_purchases([
        _line("2026-03-02", "1_1", "Milk", 50.0, channel="online"), _bank("2026-03-04", "a", 52.0),
    ])
    assert stats["total_spend"] == 52.0


def test_bank_coverage_is_per_store():
    stats = analyze_purchases([
        _line("2026-03-05", "c1", "Milk", 12.0, store="Coles"),
        _bank("2026-03-01", "a", 40.0), _bank("2026-03-10", "b", 40.0),
    ])
    assert stats["total_spend"] == 92.0
    assert {s["store"]: s["share"] for s in stats["store_spend"]} == {"Woolworths": 87, "Coles": 13}


def test_amended_order_keeps_the_later_invoice():
    names = ["Milk", "Eggs", "Bread", "Tea"]
    rows = [_line("2023-05-01", "1_100", n, 10.0) for n in names]
    rows += [_line("2023-05-01", "1_200", n, 10.0) for n in names + ["Jam"]]
    stats = analyze_purchases(rows)
    assert stats["total_spend"] == 50.0
    assert stats["total_shops"] == 1
    assert stats["total_items"] == 5
    assert stats["top_by_frequency"][0]["orders"] == 1


def test_small_same_day_shops_are_not_treated_as_amended():
    stats = analyze_purchases([
        _line("2023-05-01", "1_100", "Milk", 3.0), _line("2023-05-01", "1_200", "Milk", 3.0),
    ])
    assert stats["total_shops"] == 2


def test_different_same_day_orders_both_count():
    stats = analyze_purchases(
        [_line("2023-05-01", "1_100", n, 5.0) for n in "abcde"]
        + [_line("2023-05-01", "1_200", n, 5.0) for n in "vwxyz"])
    assert stats["total_spend"] == 50.0


def test_pending_copy_of_a_posted_payment_counts_once():
    stats = analyze_purchases([
        _bank("2026-10-26", "pending", 210.44, value_date=False),
        _bank("2026-10-28", "posted", 210.44),
    ])
    assert stats["total_spend"] == 210.44
    assert stats["total_shops"] == 1


def test_same_amount_shops_without_value_dates_both_count():
    stats = analyze_purchases([
        _bank("2026-10-26", "a", 9.0, store="ALDI", value_date=False),
        _bank("2026-10-27", "b", 9.0, store="ALDI", value_date=False),
    ])
    assert stats["total_shops"] == 2


def test_bank_only_period_has_no_products():
    stats = analyze_purchases([_bank("2026-10-05", "a", 90.0)])
    assert stats["total_spend"] == 90.0
    assert stats["total_items"] == 0
    assert stats["top_by_spend"] == []
    assert stats["category_spend"] == []


def _insert(db, rows):
    for r in rows:
        db.execute(
            "INSERT INTO purchases (order_date, basket_id, store, product_name, quantity, line_total, origin)"
            " VALUES (:order_date, :basket_id, :store, :product_name, :quantity, :line_total, :origin)", r)
    db.commit()


def test_window_edge_does_not_split_a_shop_from_its_payment(db):
    _insert(db, [_bank("2026-02-01", "first", 20.0), _line("2026-03-02", "1_1", "Milk", 50.0),
                 _bank("2026-03-04", "a", 51.0)])
    assert analyze_purchases(load_purchases(db, start="2026-03-01"))["total_spend"] == 51.0
    assert [r["line_total"] for r in load_spend(db, start="2026-03-01")] == [51.0]


def test_average_spend_per_shop_ignores_duplicates(db):
    _insert(db, [_line("2026-03-02", "1_1", "Milk", 50.0), _bank("2026-03-04", "a", 60.0)])
    assert average_spend_per_shop(db) == 60.0


def test_budget_on_spend_page_counts_each_shop_once(client, db):
    from datetime import date
    login(client)
    today = date.today()
    day = today.replace(day=1).isoformat()
    _insert(db, [_line(day, "1_1", "Milk", 50.0), _bank(day, "a", 60.0)])
    from services.budget import budget_status
    assert budget_status(load_spend(db), 100.0, today=today)["spent"] == 60.0
