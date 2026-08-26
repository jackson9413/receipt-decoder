"""
Unit tests for receipt-decoder — exercises vendor detection, date parsing,
totals extraction, line-item extraction, payment method detection, scoring,
and insight/flag generation.
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

# Allow running tests without installing the package
sys.path.insert(0, str(Path(__file__).resolve().parent))

import app as app_module  # noqa: E402
from app import (
    VENDOR_DB,
    find_vendor,
    parse_date,
    parse_money,
    extract_totals,
    extract_items,
    extract_payment_method,
    compute_parse_score,
    generate_insights,
    generate_flags,
    category_from_keywords,
    to_float,
)


class TestParseMoney(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(parse_money("$123.45"), 123.45)
        self.assertEqual(parse_money("Total: $1,234.56"), 1234.56)
        self.assertIsNone(parse_money("no money here"))
        self.assertIsNone(parse_money(""))

    def test_no_dollar_sign(self):
        self.assertEqual(parse_money("Total 99.99"), 99.99)


class TestToFloat(unittest.TestCase):
    def test_strips_commas(self):
        self.assertEqual(to_float("1,234.56"), 1234.56)
        self.assertEqual(to_float("42.00"), 42.0)
        self.assertIsNone(to_float("abc"))


class TestParseDate(unittest.TestCase):
    def test_iso(self):
        self.assertEqual(parse_date("Date: 2026-08-22 14:23"), "2026-08-22")

    def test_us_slash(self):
        self.assertEqual(parse_date("08/22/2026 Register 3"), "2026-08-22")

    def test_short_year(self):
        self.assertEqual(parse_date("08/22/26"), "2026-08-22")

    def test_dot_format(self):
        self.assertEqual(parse_date("22.08.2026"), "2026-08-22")

    def test_month_name(self):
        self.assertEqual(parse_date("22 Aug 2026"), "2026-08-22")
        self.assertEqual(parse_date("September 3, 2026"), "2026-09-03")

    def test_none(self):
        self.assertIsNone(parse_date("no date here"))
        self.assertIsNone(parse_date(""))


class TestFindVendor(unittest.TestCase):
    def test_apple(self):
        v, c, s, d = find_vendor("APPLE STORE #R098")
        self.assertEqual(v, "Apple Store")
        self.assertEqual(c, "tech")
        self.assertEqual(d, 1)

    def test_uber(self):
        v, c, s, d = find_vendor("UBER TRIP HELP.UBER.COM")
        self.assertEqual(v, "Uber")
        self.assertEqual(c, "travel")
        self.assertEqual(d, 0)

    def test_delta(self):
        v, c, s, d = find_vendor("DELTA AIR LINES\nConfirmation: ABC123")
        self.assertEqual(v, "Delta Airlines")
        self.assertEqual(c, "travel")
        self.assertEqual(d, 1)

    def test_hotel_generic(self):
        v, c, s, d = find_vendor("WESTIN HOTEL\n123 Main St")
        self.assertEqual(v, "Westin")
        self.assertEqual(c, "travel")

    def test_restaurant_generic(self):
        v, c, s, d = find_vendor("MAMA'S BISTRO\nServer: Alice")
        self.assertEqual(v, "Restaurant (generic)")
        self.assertEqual(c, "meals")

    def test_unknown(self):
        v, c, s, d = find_vendor("XYZ Corp Receipt")
        self.assertIsNone(v)


class TestExtractPaymentMethod(unittest.TestCase):
    def test_visa_with_last4(self):
        method, last4 = extract_payment_method("Paid   VISA ****4242")
        self.assertEqual(method, "Visa")
        self.assertEqual(last4, "4242")

    def test_amex(self):
        method, last4 = extract_payment_method("AMEX ****1009")
        self.assertEqual(method, "American Express")
        self.assertEqual(last4, "1009")

    def test_no_match(self):
        method, last4 = extract_payment_method("Paid in Cash")
        # 'cash' is in our list
        self.assertEqual(method, "Cash")
        self.assertIsNone(last4)


class TestExtractTotals(unittest.TestCase):
    def test_subtotal_tax_total(self):
        text = """Apple Store
Subtotal                      127.00
Tax                             10.16
TOTAL                         137.16"""
        t = extract_totals(text)
        self.assertEqual(t["subtotal"], 127.00)
        self.assertEqual(t["tax"], 10.16)
        self.assertEqual(t["total"], 137.16)

    def test_tip(self):
        text = """Uber
Fare               38.50
Subtotal           40.50
Tax                 3.44
Tip                 5.00
TOTAL              48.94"""
        t = extract_totals(text)
        self.assertEqual(t["subtotal"], 40.50)
        self.assertEqual(t["tax"], 3.44)
        self.assertEqual(t["tip"], 5.00)
        self.assertEqual(t["total"], 48.94)

    def test_total_only_fallback(self):
        text = """Foo
Receipt
$15.99 was charged"""
        t = extract_totals(text)
        self.assertEqual(t["total"], 15.99)
        self.assertIsNone(t["subtotal"])


class TestExtractItems(unittest.TestCase):
    def test_qty_desc_price(self):
        text = """Starbucks
Grande Latte            5.45
Blueberry Muffin        3.95
Subtotal                9.40
Tax                     0.82"""
        items = extract_items(text)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["desc"], "Grande Latte")
        self.assertEqual(items[0]["price"], 5.45)
        self.assertEqual(items[1]["price"], 3.95)

    def test_no_qty(self):
        text = """Coffee Shop
Sandwich       $12.99
Subtotal       12.99"""
        items = extract_items(text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["qty"], 1)
        self.assertEqual(items[0]["price"], 12.99)

    def test_skips_labels(self):
        text = """Receipt
Subtotal  20.00
Tax       1.60
Total    21.60
VISA ****1234"""
        items = extract_items(text)
        # Nothing real to extract; labels should be skipped
        self.assertEqual(items, [])

    def test_empty(self):
        self.assertEqual(extract_items(""), [])
        self.assertEqual(extract_items(None), [])


class TestCategoryFromKeywords(unittest.TestCase):
    def test_meals(self):
        self.assertEqual(category_from_keywords("sandwich and salad"), "meals")
    def test_fuel(self):
        self.assertEqual(category_from_keywords("unleaded gas"), "fuel")
    def test_none(self):
        self.assertIsNone(category_from_keywords("xylophone widget"))


class TestComputeParseScore(unittest.TestCase):
    def test_perfect_receipt(self):
        parsed = {
            "vendor_norm": "Apple Store",
            "receipt_date": "2026-08-22",
            "subtotal": 127.00,
            "tax": 10.16,
            "tip": 0,
            "total": 137.16,
            "items": [{"qty": 1, "desc": "x", "price": 1}] * 5,
            "payment_method": "Visa",
        }
        text = "$137.16 Apple Store VISA"
        score, axes, verdict = compute_parse_score(parsed, text)
        self.assertGreaterEqual(score, 88)
        self.assertEqual(verdict, "Excellent")
        self.assertEqual(axes["vendor_identified"], 100.0)
        self.assertEqual(axes["date_identified"], 100.0)
        self.assertEqual(axes["payment_identified"], 100.0)
        self.assertEqual(axes["currency_present"], 100.0)

    def test_failed_receipt(self):
        parsed = {
            "vendor_norm": None,
            "receipt_date": None,
            "subtotal": None,
            "tax": None,
            "tip": None,
            "total": None,
            "items": [],
            "payment_method": None,
        }
        score, axes, verdict = compute_parse_score(parsed, "no money here")
        self.assertLess(score, 35)
        self.assertEqual(verdict, "Failed")
        self.assertEqual(axes["vendor_identified"], 0.0)

    def test_totals_inconsistent(self):
        parsed = {
            "vendor_norm": "X",
            "receipt_date": "2026-08-22",
            "subtotal": 100.0,
            "tax": 8.0,
            "tip": 0,
            "total": 200.0,  # way off
            "items": [{"qty": 1, "desc": "x", "price": 1}],
            "payment_method": "Visa",
        }
        text = "$200.00"
        score, axes, _ = compute_parse_score(parsed, text)
        self.assertLess(axes["totals_consistent"], 30)

    def test_totals_slight_drift(self):
        parsed = {
            "vendor_norm": "X",
            "receipt_date": "2026-08-22",
            "subtotal": 100.0,
            "tax": 8.0,
            "tip": 0,
            "total": 109.5,  # off by $1.50 / $109.5 = 1.4%
            "items": [{"qty": 1, "desc": "x", "price": 1}],
            "payment_method": "Visa",
        }
        text = "$109.50"
        score, axes, _ = compute_parse_score(parsed, text)
        self.assertGreaterEqual(axes["totals_consistent"], 80)

    def test_items_count_tiers(self):
        base = {"vendor_norm": "X", "receipt_date": "2026-08-22",
                "subtotal": 10, "tax": 0, "tip": 0, "total": 10,
                "payment_method": "Visa"}
        for n, expected in [(0, 10.0), (1, 45.0), (3, 75.0), (5, 100.0)]:
            parsed = {**base, "items": [{"qty": 1, "desc": "x", "price": 1}] * n}
            _, axes, _ = compute_parse_score(parsed, "$10")
            self.assertEqual(axes["items_extracted"], expected, f"n={n}")


class TestInsightsAndFlags(unittest.TestCase):
    def test_missing_vendor_insight(self):
        parsed = {"vendor_norm": None, "total": 50, "subtotal": 50, "tax": 0}
        insights = generate_insights(parsed, {}, "Usable")
        self.assertTrue(any("Vendor not identified" in s for s in insights))

    def test_deductible_insight_for_travel(self):
        parsed = {"vendor_norm": "Delta Airlines", "category": "travel",
                  "subcategory": "airfare", "deductible": 1,
                  "total": 405.50, "subtotal": 345.00, "tax": 48.50}
        insights = generate_insights(parsed, {}, "Good")
        self.assertTrue(any("deductible" in s.lower() for s in insights))

    def test_large_amount_flag(self):
        parsed = {"vendor_norm": "X", "total": 2500.0, "subtotal": 2400, "tax": 100, "tip": 0, "category": "tech", "subcategory": "hardware"}
        flags = generate_flags(parsed, {})
        self.assertTrue(any("Large amount" in s for s in flags))

    def test_bar_alcohol_flag(self):
        parsed = {"vendor_norm": "Y", "total": 50, "subtotal": 50, "tax": 0, "category": "meals", "subcategory": "bar"}
        flags = generate_flags(parsed, {})
        self.assertTrue(any("Bar/alcohol" in s for s in flags))


class TestEndToEndApp(unittest.TestCase):
    """Integration test of the Flask app via the test client."""

    def setUp(self):
        # Use a temp DB so tests don't pollute the real one
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        app_module.DB_PATH = Path(self.tmp.name)
        app_module.init_db()
        self.client = app_module.app.test_client()

    def tearDown(self):
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_parse_apple(self):
        r = self.client.post("/api/parse", json={
            "raw_text": """APPLE STORE
2026-08-22
Magic Mouse        79.00
Subtotal         127.00
Tax               10.16
TOTAL            137.16
VISA ****4242""",
            "business_pct": 100,
            "notes": "office gear"
        })
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        rec = data["receipt"]
        self.assertEqual(rec["vendor_norm"], "Apple Store")
        self.assertEqual(rec["category"], "tech")
        self.assertEqual(rec["total"], 137.16)
        self.assertEqual(rec["receipt_date"], "2026-08-22")
        self.assertEqual(rec["payment_method"], "Visa")
        self.assertEqual(rec["last4"], "4242")
        self.assertEqual(rec["deductible"], 1)
        self.assertGreater(rec["parse_score"], 70)
        self.assertIn("id", rec)
        self.assertGreater(len(rec["items"]), 0)
        self.assertGreater(len(rec["insights"]), 0)

    def test_parse_uber(self):
        r = self.client.post("/api/parse", json={
            "raw_text": """UBER TRIP
2026-08-23
Fare               38.50
Subtotal           40.50
Tax                 3.44
Tip                 5.00
TOTAL              48.94
AMEX ****1009"""
        })
        self.assertEqual(r.status_code, 200)
        rec = r.get_json()["receipt"]
        self.assertEqual(rec["vendor_norm"], "Uber")
        self.assertEqual(rec["category"], "travel")
        self.assertEqual(rec["payment_method"], "American Express")
        self.assertEqual(rec["last4"], "1009")
        self.assertEqual(rec["tip"], 5.0)

    def test_parse_empty(self):
        r = self.client.post("/api/parse", json={"raw_text": ""})
        self.assertEqual(r.status_code, 400)

    def test_list_and_rate(self):
        self.client.post("/api/parse", json={"raw_text": "Test receipt\nTOTAL  $10.00"})
        r = self.client.get("/api/receipts")
        self.assertEqual(r.status_code, 200)
        receipts = r.get_json()["receipts"]
        self.assertGreater(len(receipts), 0)
        rid = receipts[0]["id"]
        # Rate
        r2 = self.client.post(f"/api/receipts/{rid}/rate", json={"rating": 4})
        self.assertEqual(r2.status_code, 200)
        r3 = self.client.get(f"/api/receipts/{rid}")
        self.assertEqual(r3.get_json()["receipt"]["rating"], 4)

    def test_export(self):
        r = self.client.post("/api/parse", json={"raw_text": "Apple Store\n2026-08-22\nTOTAL  $10.00\nVISA ****4242"})
        rid = r.get_json()["receipt"]["id"]
        rj = self.client.get(f"/api/export/{rid}.json")
        self.assertEqual(rj.status_code, 200)
        self.assertEqual(rj.mimetype, "application/json")
        data = json.loads(rj.data)
        self.assertEqual(data["vendor_norm"], "Apple Store")
        rm = self.client.get(f"/api/export/{rid}.md")
        self.assertEqual(rm.status_code, 200)
        self.assertEqual(rm.mimetype, "text/markdown")
        self.assertIn("Apple Store", rm.data.decode())

    def test_stats(self):
        self.client.post("/api/parse", json={"raw_text": "Apple Store\nTOTAL  $10.00\nVISA"})
        self.client.post("/api/parse", json={"raw_text": "Delta Airlines\nTOTAL  $200.00\nAMEX"})
        r = self.client.get("/api/stats")
        self.assertEqual(r.status_code, 200)
        stats = r.get_json()["stats"]
        self.assertGreaterEqual(stats["count"], 2)
        self.assertGreater(stats["total_spend"], 0)
        self.assertGreater(stats["deductible_total"], 0)


class TestVendorDbSanity(unittest.TestCase):
    def test_no_duplicate_names(self):
        names = [v["name"] for v in VENDOR_DB]
        self.assertEqual(len(names), len(set(names)), "Duplicate vendor names found")

    def test_all_vendors_have_patterns(self):
        for v in VENDOR_DB:
            self.assertGreater(len(v["p"]), 0, f"{v['name']} has no patterns")
            self.assertIn(v["cat"], {"tech", "office", "travel", "meals", "groceries",
                                     "shopping", "fuel", "subscriptions", "utilities",
                                     "health", "home"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
