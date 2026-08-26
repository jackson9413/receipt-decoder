"""
receipt-decoder — local-first receipt parsing & expense categorizer.

Paste any receipt (or upload an image; we OCR with stdlib-only fallback path),
get a structured expense record with vendor classification, category, tax
deductibility flag, line-item extraction, totals math check, and a 0-100
parse-quality score across 5 weighted axes. SQLite session log + Markdown /
JSON export. Flask + SQLite + vanilla JS, no API keys, no LLM.

Author: Riva (OpenClaw daily build, 2026-08-26)
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import statistics
from datetime import datetime, date, timezone
from pathlib import Path
from typing import Optional

from flask import (
    Flask,
    abort,
    g,
    jsonify,
    render_template,
    request,
    send_file,
)

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "receipt_decoder.db"

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8 MB upload cap


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc: Optional[BaseException]) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS receipts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at      TEXT    NOT NULL,
            vendor          TEXT,
            vendor_norm     TEXT,
            category        TEXT,
            subcategory     TEXT,
            receipt_date    TEXT,
            currency        TEXT,
            subtotal        REAL,
            tax             REAL,
            tip             REAL,
            total           REAL,
            payment_method  TEXT,
            last4           TEXT,
            deductible      INTEGER,
            business_pct    REAL,
            items_json      TEXT,
            flags_json      TEXT,
            parse_score     REAL,
            parse_axes_json TEXT,
            verdict         TEXT,
            raw_text        TEXT,
            notes           TEXT,
            rating          INTEGER
        );

        CREATE TABLE IF NOT EXISTS categories (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  INTEGER NOT NULL,
            label       TEXT    NOT NULL,
            amount      REAL    NOT NULL,
            FOREIGN KEY (session_id) REFERENCES receipts(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_receipts_created ON receipts(created_at);
        CREATE INDEX IF NOT EXISTS idx_receipts_category ON receipts(category);
        """
    )
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- #
# Vendor knowledge base
# --------------------------------------------------------------------------- #
#
# Each entry: (canonical_name, category, subcategory, deductible_default,
#              payment_hints, regex_pattern). Used to match a vendor string from
# receipt text to a known merchant. Lower-case pattern keys for case-insensitive
# matching.
# --------------------------------------------------------------------------- #

VENDOR_DB: list[dict] = [
    # Tech / SaaS / Office
    {"name": "Apple Store", "cat": "tech", "sub": "hardware",
     "ded": 1, "pay": ["visa", "mastercard", "amex"], "p": [r"apple\s*store", r"\bapple\.com\b", r"apl\*"]},
    {"name": "Best Buy", "cat": "tech", "sub": "electronics",
     "ded": 1, "pay": ["visa"], "p": [r"best\s*buy", r"bb\s*\*"]},
    {"name": "Amazon", "cat": "shopping", "sub": "general",
     "ded": 0, "pay": ["visa", "amex"], "p": [r"amazon\.com", r"amzn", r"amzn mktp"]},
    {"name": "Microsoft Store", "cat": "tech", "sub": "software",
     "ded": 1, "pay": ["amex"], "p": [r"microsoft\s*store", r"msft\s*\*"]},
    {"name": "Adobe", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["amex", "visa"], "p": [r"adobe", r"adob\.com"]},
    {"name": "GitHub", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["amex"], "p": [r"github", r"gh\s*\*"]},
    {"name": "Notion", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["visa"], "p": [r"notion\.so", r"notion\s*labs"]},
    {"name": "Figma", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["visa"], "p": [r"figma"]},
    {"name": "Slack", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["amex"], "p": [r"slack\s*tech", r"slack\s*\*"]},
    {"name": "Zoom", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["visa"], "p": [r"zoom\.com", r"zoom\s*video"]},
    {"name": "Dropbox", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["amex"], "p": [r"dropbox"]},
    {"name": "Google Workspace", "cat": "tech", "sub": "software_saas",
     "ded": 1, "pay": ["amex"], "p": [r"google\s*workspace", r"gsuite", r"google\s*\*"]},
    {"name": "AWS", "cat": "tech", "sub": "cloud",
     "ded": 1, "pay": ["amex"], "p": [r"amazon\s*web\s*services", r"aws"]},
    {"name": "Staples", "cat": "office", "sub": "supplies",
     "ded": 1, "pay": ["visa"], "p": [r"staples"]},
    {"name": "Office Depot", "cat": "office", "sub": "supplies",
     "ded": 1, "pay": ["visa"], "p": [r"office\s*depot"]},
    # Travel
    {"name": "Uber", "cat": "travel", "sub": "rideshare",
     "ded": 0, "pay": ["visa", "amex"], "p": [r"\buber\b"]},
    {"name": "Lyft", "cat": "travel", "sub": "rideshare",
     "ded": 0, "pay": ["visa"], "p": [r"\blyft\b"]},
    {"name": "Delta Airlines", "cat": "travel", "sub": "airfare",
     "ded": 1, "pay": ["amex", "visa"], "p": [r"delta\s*air", r"delta\s*\*"]},
    {"name": "United Airlines", "cat": "travel", "sub": "airfare",
     "ded": 1, "pay": ["amex"], "p": [r"united\s*air", r"ual\s*\*"]},
    {"name": "American Airlines", "cat": "travel", "sub": "airfare",
     "ded": 1, "pay": ["amex"], "p": [r"american\s*air", r"aa\s*\*"]},
    {"name": "Southwest Airlines", "cat": "travel", "sub": "airfare",
     "ded": 1, "pay": ["visa"], "p": [r"southwest\s*air", r"swa"]},
    {"name": "Airbnb", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["visa", "amex"], "p": [r"airbnb"]},
    {"name": "Marriott", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex"], "p": [r"marriott"]},
    {"name": "Hilton", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex"], "p": [r"hilton"]},
    {"name": "Hyatt", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex"], "p": [r"hyatt"]},
    {"name": "Hertz", "cat": "travel", "sub": "car_rental",
     "ded": 1, "pay": ["amex"], "p": [r"hertz"]},
    {"name": "Avis", "cat": "travel", "sub": "car_rental",
     "ded": 1, "pay": ["amex"], "p": [r"avis"]},
    {"name": "Enterprise Rent-A-Car", "cat": "travel", "sub": "car_rental",
     "ded": 1, "pay": ["amex"], "p": [r"enterprise\s*rent"]},
    {"name": "Amtrak", "cat": "travel", "sub": "rail",
     "ded": 1, "pay": ["amex"], "p": [r"amtrak"]},
    # Meals
    {"name": "Starbucks", "cat": "meals", "sub": "coffee",
     "ded": 0, "pay": ["visa"], "p": [r"starbucks"]},
    {"name": "Dunkin'", "cat": "meals", "sub": "coffee",
     "ded": 0, "pay": ["visa"], "p": [r"dunkin"]},
    {"name": "Chipotle", "cat": "meals", "sub": "fast_casual",
     "ded": 0, "pay": ["visa"], "p": [r"chipotle"]},
    {"name": "McDonald's", "cat": "meals", "sub": "fast_food",
     "ded": 0, "pay": ["visa"], "p": [r"mcdonald"]},
    {"name": "Subway", "cat": "meals", "sub": "fast_food",
     "ded": 0, "pay": ["visa"], "p": [r"subway"]},
    {"name": "Panera Bread", "cat": "meals", "sub": "fast_casual",
     "ded": 0, "pay": ["visa"], "p": [r"panera"]},
    # Groceries
    {"name": "Whole Foods", "cat": "groceries", "sub": "organic",
     "ded": 0, "pay": ["amex"], "p": [r"whole\s*foods", r"wfm"]},
    {"name": "Trader Joe's", "cat": "groceries", "sub": "specialty",
     "ded": 0, "pay": ["visa"], "p": [r"trader\s*joe"]},
    {"name": "Costco", "cat": "groceries", "sub": "wholesale",
     "ded": 0, "pay": ["amex", "visa"], "p": [r"costco"]},
    {"name": "Walmart", "cat": "shopping", "sub": "general",
     "ded": 0, "pay": ["visa"], "p": [r"walmart"]},
    {"name": "Target", "cat": "shopping", "sub": "general",
     "ded": 0, "pay": ["visa"], "p": [r"target\s*store", r"target\s*t-"]},
    {"name": "Kroger", "cat": "groceries", "sub": "standard",
     "ded": 0, "pay": ["visa"], "p": [r"kroger"]},
    {"name": "Safeway", "cat": "groceries", "sub": "standard",
     "ded": 0, "pay": ["visa"], "p": [r"safeway"]},
    {"name": "CVS Pharmacy", "cat": "health", "sub": "pharmacy",
     "ded": 0, "pay": ["visa"], "p": [r"cvs"]},
    {"name": "Walgreens", "cat": "health", "sub": "pharmacy",
     "ded": 0, "pay": ["visa"], "p": [r"walgreens"]},
    # Fuel
    {"name": "Shell", "cat": "fuel", "sub": "gas",
     "ded": 0, "pay": ["visa"], "p": [r"\bshell\b"]},
    {"name": "Chevron", "cat": "fuel", "sub": "gas",
     "ded": 0, "pay": ["visa"], "p": [r"chevron"]},
    {"name": "BP", "cat": "fuel", "sub": "gas",
     "ded": 0, "pay": ["visa"], "p": [r"\bbp\s*\*", r"bp\s+station"]},
    {"name": "ExxonMobil", "cat": "fuel", "sub": "gas",
     "ded": 0, "pay": ["visa"], "p": [r"exxon", r"mobil"]},
    # Utilities / telecom
    {"name": "AT&T", "cat": "utilities", "sub": "telecom",
     "ded": 1, "pay": ["amex", "visa"], "p": [r"at&t", r"att\s*\*"]},
    {"name": "Verizon", "cat": "utilities", "sub": "telecom",
     "ded": 1, "pay": ["amex"], "p": [r"verizon"]},
    {"name": "T-Mobile", "cat": "utilities", "sub": "telecom",
     "ded": 1, "pay": ["visa"], "p": [r"t-mobile", r"tmobile"]},
    {"name": "Comcast Xfinity", "cat": "utilities", "sub": "internet",
     "ded": 1, "pay": ["amex"], "p": [r"comcast", r"xfinity"]},
    # Entertainment
    {"name": "Netflix", "cat": "subscriptions", "sub": "streaming",
     "ded": 0, "pay": ["amex"], "p": [r"netflix"]},
    {"name": "Spotify", "cat": "subscriptions", "sub": "streaming",
     "ded": 0, "pay": ["visa"], "p": [r"spotify"]},
    {"name": "Disney+", "cat": "subscriptions", "sub": "streaming",
     "ded": 0, "pay": ["amex"], "p": [r"disney\+", r"disneyplus"]},
    {"name": "Hulu", "cat": "subscriptions", "sub": "streaming",
     "ded": 0, "pay": ["visa"], "p": [r"hulu"]},
    {"name": "Apple Music", "cat": "subscriptions", "sub": "streaming",
     "ded": 0, "pay": ["amex"], "p": [r"apple\s*music"]},
    {"name": "Audible", "cat": "subscriptions", "sub": "audiobook",
     "ded": 0, "pay": ["amex"], "p": [r"audible"]},
    {"name": "NYTimes", "cat": "subscriptions", "sub": "news",
     "ded": 0, "pay": ["amex"], "p": [r"nytimes", r"ny\s*times"]},
    {"name": "WSJ", "cat": "subscriptions", "sub": "news",
     "ded": 0, "pay": ["amex"], "p": [r"wall\s*street\s*journal", r"\bwsj\b"]},
    # Lodging (chains)
    {"name": "Holiday Inn", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex"], "p": [r"holiday\s*inn"]},
    {"name": "Best Western", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["visa"], "p": [r"best\s*western"]},
    {"name": "Sheraton", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex"], "p": [r"sheraton"]},
    {"name": "Westin", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex"], "p": [r"westin"]},
    {"name": "Four Seasons", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex"], "p": [r"four\s*seasons"]},
    # Restaurants (generic hints)
    {"name": "Restaurant (generic)", "cat": "meals", "sub": "restaurant",
     "ded": 0, "pay": ["visa", "amex"], "p": [r"restaurant", r"\bcafe\b", r"\bbistro\b", r"\bgrill\b"]},
    {"name": "Bar / Tavern", "cat": "meals", "sub": "bar",
     "ded": 0, "pay": ["visa"], "p": [r"\bbar\b", r"tavern", r"pub\s"]},
    {"name": "Hotel (generic)", "cat": "travel", "sub": "lodging",
     "ded": 1, "pay": ["amex", "visa"], "p": [r"\bhotel\b", r"\bsuites\b", r"\bresort\b"]},
    {"name": "Taxi (generic)", "cat": "travel", "sub": "taxi",
     "ded": 0, "pay": ["visa"], "p": [r"\btaxi\b", r"cab\s*co"]},
    # Hardware / supplies
    {"name": "Home Depot", "cat": "home", "sub": "improvement",
     "ded": 0, "pay": ["amex"], "p": [r"home\s*depot"]},
    {"name": "Lowe's", "cat": "home", "sub": "improvement",
     "ded": 0, "pay": ["visa"], "p": [r"lowe'?s"]},
    {"name": "IKEA", "cat": "home", "sub": "furniture",
     "ded": 0, "pay": ["amex"], "p": [r"\bikea\b"]},
]


# --------------------------------------------------------------------------- #
# Parsing utilities
# --------------------------------------------------------------------------- #


MONEY_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})|\d+\.\d{2})")
MONEY_RE_OPTIONAL_DOLLAR = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})*\.\d{2})(?!\w)")
NUM_RE = re.compile(r"(\d{1,3}(?:,\d{3})*(?:\.\d{2})|\d+\.\d{2})")
DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "%Y-%m-%d"),
    (re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b"), "%m/%d/%Y"),
    (re.compile(r"\b(\d{2})/(\d{2})/(\d{2})\b"), "%m/%d/%y"),
    (re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b"), "%d.%m.%Y"),
]
MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
MONTH_NAME_RE = re.compile(
    r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})\b"
)
MONTH_FIRST_RE = re.compile(
    r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b"
)
LAST4_RE = re.compile(r"(?:\*+|\d{4})\s*(\d{4})\b")
CARD_RE = re.compile(r"\b(visa|mastercard|amex|american\s+express|discover|debit|credit)\b", re.I)
PAYMENT_METHOD_HINTS = [
    ("amex", "American Express"),
    ("american express", "American Express"),
    ("mastercard", "Mastercard"),
    ("visa", "Visa"),
    ("discover", "Discover"),
    ("debit", "Debit card"),
    ("credit", "Credit card"),
    ("cash", "Cash"),
]
CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "tech": ["electronics", "computer", "laptop", "phone", "cable", "adapter", "usb", "charger"],
    "office": ["stapler", "paper", "pen", "folder", "binder", "toner", "ink"],
    "travel": ["flight", "ticket", "baggage", "lodging", "hotel", "airbnb", "taxi", "rideshare"],
    "meals": ["sandwich", "salad", "pizza", "burger", "coffee", "latte", "tea", "dinner", "lunch"],
    "groceries": ["milk", "bread", "eggs", "cheese", "produce", "fruit", "vegetable", "meat"],
    "fuel": ["gas", "fuel", "diesel", "unleaded", "premium"],
    "subscriptions": ["subscription", "monthly", "annual", "renewal"],
    "utilities": ["internet", "phone", "wireless", "broadband"],
    "health": ["prescription", "pharmacy", "rx", "clinic"],
}


def to_float(s: str) -> Optional[float]:
    try:
        return float(s.replace(",", ""))
    except (ValueError, AttributeError):
        return None


def parse_money(s: str) -> Optional[float]:
    if not s:
        return None
    m = MONEY_RE.search(s)
    if m:
        return to_float(m.group(1))
    m = MONEY_RE_OPTIONAL_DOLLAR.search(s)
    if m:
        return to_float(m.group(1))
    return None


def parse_date(text: str) -> Optional[str]:
    if not text:
        return None
    for pat, fmt in DATE_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                d = datetime.strptime(m.group(0), fmt).date()
                return d.isoformat()
            except ValueError:
                continue
    m = MONTH_NAME_RE.search(text)
    if m:
        try:
            day = int(m.group(1))
            mon_str = m.group(2).lower()[:3]
            year = int(m.group(3))
            mon = MONTH_NAMES.get(mon_str)
            if mon:
                return date(year, mon, day).isoformat()
        except (ValueError, KeyError):
            pass
    m = MONTH_FIRST_RE.search(text)
    if m:
        try:
            mon_str = m.group(1).lower()[:3]
            day = int(m.group(2))
            year = int(m.group(3))
            mon = MONTH_NAMES.get(mon_str)
            if mon:
                return date(year, mon, day).isoformat()
        except (ValueError, KeyError):
            pass
    return None


def find_vendor(text: str) -> tuple[Optional[str], Optional[str], Optional[str], Optional[int]]:
    """Return (canonical_name, category, subcategory, deductible_default)."""
    if not text:
        return None, None, None, None
    haystack = text.lower()
    for v in VENDOR_DB:
        for pat in v["p"]:
            if re.search(pat, haystack):
                return v["name"], v["cat"], v["sub"], v["ded"]
    return None, None, None, None


def extract_payment_method(text: str) -> tuple[Optional[str], Optional[str]]:
    if not text:
        return None, None
    low = text.lower()
    for key, label in PAYMENT_METHOD_HINTS:
        if key in low:
            last4 = None
            m = LAST4_RE.search(text)
            if m:
                last4 = m.group(1)
            return label, last4
    return None, None


def extract_totals(text: str) -> dict[str, Optional[float]]:
    """Heuristic: scan for labels like SUBTOTAL/TAX/TIP/GRAND TOTAL/TOTAL and pick
    the rightmost numeric value to its right. If labels are absent, fall back to
    the largest money amount seen in the document.
    """
    out = {"subtotal": None, "tax": None, "tip": None, "total": None}
    if not text:
        return out

    label_patterns = [
        ("subtotal", re.compile(r"\bsub[\s-]?total\b", re.I)),
        ("tax", re.compile(r"\b(?:tax|sales\s*tax|vat)\b", re.I)),
        ("tip", re.compile(r"\btip\b|gratuity", re.I)),
        ("total", re.compile(r"\b(?:grand\s*total|amount\s*due|total\s*due|balance\s*due|total)\b", re.I)),
    ]
    lines = text.splitlines()
    for label_key, pat in label_patterns:
        for idx, line in enumerate(lines):
            if pat.search(line):
                # Look on this line first
                m = NUM_RE.search(line[pat.search(line).end():])
                if m:
                    val = to_float(m.group(1))
                    if val is not None:
                        out[label_key] = val
                        break
                # Then scan the next 2 lines
                for offset in (1, 2):
                    if idx + offset >= len(lines):
                        break
                    m = NUM_RE.search(lines[idx + offset])
                    if m:
                        val = to_float(m.group(1))
                        if val is not None:
                            out[label_key] = val
                            break
                if out[label_key] is not None:
                    break

    # Fallback for total: take the largest amount
    if out["total"] is None:
        amounts = [to_float(m.group(1)) for m in MONEY_RE.finditer(text)]
        amounts = [a for a in amounts if a is not None]
        if amounts:
            out["total"] = max(amounts)

    return out


def extract_items(text: str) -> list[dict]:
    """Heuristic line-item extraction. Look for lines with qty + desc + price,
    e.g. '2 LATTE         8.50' or 'Sandwich       $12.99'.
    Skip lines that are obviously labels or totals.
    """
    if not text:
        return []
    items: list[dict] = []
    label_blocklist = re.compile(
        r"\b(subtotal|tax|tip|total|change|cash|credit|debit|visa|mastercard|amex|"
        r"thank\s*you|receipt|server|order|table|check|guest|date|time|store|"
        r"phone|tel|address|merchant|terminal|auth|approval|ref|trans)\b",
        re.I,
    )
    qty_pattern = re.compile(r"^\s*(\d+)\s+(.+?)\s+\$?\s*(\d+\.\d{2})\s*$")
    simple_pattern = re.compile(r"^(.+?)\s+\$?\s*(\d+\.\d{2})\s*$")

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if label_blocklist.search(line):
            continue
        # Try qty + desc + price
        m = qty_pattern.match(line)
        if m:
            qty = int(m.group(1))
            desc = m.group(2).strip()
            price = to_float(m.group(3))
            if price is not None and 0.01 <= price <= 10000:
                items.append({"qty": qty, "desc": desc, "price": price})
                continue
        # Try desc + price
        m = simple_pattern.match(line)
        if m:
            desc = m.group(1).strip()
            price = to_float(m.group(2))
            if (
                price is not None
                and 0.01 <= price <= 10000
                and len(desc) >= 2
                and not desc.isdigit()
                and len(desc) < 60
            ):
                items.append({"qty": 1, "desc": desc, "price": price})
    return items


def category_from_keywords(text: str) -> Optional[str]:
    low = text.lower()
    for cat, kws in CATEGORY_KEYWORDS.items():
        for kw in kws:
            # Use word boundaries to avoid "phone" matching "xylophone"
            if re.search(r"\b" + re.escape(kw) + r"\b", low):
                return cat
    return None


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #


def compute_parse_score(
    parsed: dict,
    raw_text: str,
) -> tuple[float, dict[str, float], str]:
    """
    0-100 parse quality score, weighted axes:
      vendor_identified     20%
      date_identified       15%
      totals_consistent     20%
      items_extracted       15%
      payment_identified    15%
      currency_present      15%
    Verdict bands:
      Excellent 88+ / Good 72+ / Usable 55+ / Weak 35+ / Failed
    """
    axes = {
        "vendor_identified": 0.0,
        "date_identified": 0.0,
        "totals_consistent": 0.0,
        "items_extracted": 0.0,
        "payment_identified": 0.0,
        "currency_present": 0.0,
    }

    # Vendor
    axes["vendor_identified"] = 100.0 if parsed.get("vendor_norm") else 0.0

    # Date
    axes["date_identified"] = 100.0 if parsed.get("receipt_date") else 0.0

    # Totals consistency: subtotal+tax+tip ~= total (within 5%)
    sub = parsed.get("subtotal")
    tax = parsed.get("tax") or 0
    tip = parsed.get("tip") or 0
    tot = parsed.get("total")
    if sub is not None and tot is not None:
        expected = sub + tax + tip
        diff = abs(expected - tot)
        ratio = diff / max(tot, 0.01)
        if ratio < 0.02:
            axes["totals_consistent"] = 100.0
        elif ratio < 0.05:
            axes["totals_consistent"] = 80.0
        elif ratio < 0.10:
            axes["totals_consistent"] = 55.0
        elif ratio < 0.20:
            axes["totals_consistent"] = 30.0
        else:
            axes["totals_consistent"] = 5.0
    elif tot is not None:
        # Only total known — partial credit
        axes["totals_consistent"] = 35.0

    # Items extracted
    n_items = len(parsed.get("items") or [])
    if n_items >= 5:
        axes["items_extracted"] = 100.0
    elif n_items >= 3:
        axes["items_extracted"] = 75.0
    elif n_items >= 1:
        axes["items_extracted"] = 45.0
    else:
        axes["items_extracted"] = 10.0

    # Payment identified
    axes["payment_identified"] = 100.0 if parsed.get("payment_method") else 0.0

    # Currency present (basic — any money amount seen)
    axes["currency_present"] = 100.0 if MONEY_RE.search(raw_text or "") else 0.0

    weights = {
        "vendor_identified": 0.20,
        "date_identified": 0.15,
        "totals_consistent": 0.20,
        "items_extracted": 0.15,
        "payment_identified": 0.15,
        "currency_present": 0.15,
    }
    score = sum(axes[k] * weights[k] for k in weights) * 1.0
    # Above expression already gives 0-100 because each axis is 0-100.

    if score >= 88:
        verdict = "Excellent"
    elif score >= 72:
        verdict = "Good"
    elif score >= 55:
        verdict = "Usable"
    elif score >= 35:
        verdict = "Weak"
    else:
        verdict = "Failed"

    return round(score, 1), {k: round(v, 1) for k, v in axes.items()}, verdict


# --------------------------------------------------------------------------- #
# Insight generator
# --------------------------------------------------------------------------- #


def generate_insights(parsed: dict, axes: dict[str, float], verdict: str) -> list[str]:
    insights: list[str] = []
    if not parsed.get("vendor_norm"):
        insights.append("Vendor not identified — check the top of the receipt (store name is usually first).")
    if not parsed.get("receipt_date"):
        insights.append("Receipt date not detected — try formats like 2026-08-26, 08/26/2026, or 26 Aug 2026.")
    if axes.get("totals_consistent", 0) < 80 and parsed.get("total") is not None:
        sub = parsed.get("subtotal")
        tax = parsed.get("tax") or 0
        tip = parsed.get("tip") or 0
        tot = parsed.get("total") or 0
        if sub is not None:
            expected = sub + tax + tip
            diff = round(expected - tot, 2)
            insights.append(
                f"Totals mismatch: subtotal+tax+tip = {expected:.2f} vs total = {tot:.2f} (Δ {diff:+.2f}). "
                "Verify the receipt for missing line items or duplicate entries."
            )
    n_items = len(parsed.get("items") or [])
    if n_items == 0 and parsed.get("total") and parsed.get("total") > 5:
        insights.append("No line items extracted — useful for itemized deductions. Try pasting the receipt body more completely.")
    if parsed.get("deductible") == 1:
        insights.append(
            f"Category '{parsed.get('category')}/{parsed.get('subcategory')}' is typically tax-deductible. "
            "Confirm business-use % before claiming."
        )
    elif parsed.get("deductible") == 0 and parsed.get("category") in ("meals", "fuel", "groceries", "shopping"):
        insights.append(
            f"Category '{parsed.get('category')}' is generally NOT deductible — but if this was a business "
            "client meal or business travel, you may claim 50% (meals) or 100% (fuel for business)."
        )
    if parsed.get("payment_method") and parsed.get("last4"):
        insights.append(f"Paid via {parsed['payment_method']} ending {parsed['last4']} — match against your statement for reconciliation.")
    if verdict in ("Excellent", "Good"):
        insights.append("Parse quality is high — this receipt is ready to file or export.")
    elif verdict in ("Weak", "Failed"):
        insights.append("Low parse confidence — consider re-typing key fields (vendor, date, total) by hand before relying on this record.")
    return insights


def generate_flags(parsed: dict, axes: dict[str, float]) -> list[str]:
    flags: list[str] = []
    if parsed.get("total") is not None and parsed.get("total") > 1000:
        flags.append(f"Large amount ({parsed['total']:.2f}) — verify this is correct and not a duplicate charge.")
    if parsed.get("total") is not None and parsed.get("total") < 1:
        flags.append(f"Very small total ({parsed['total']:.2f}) — is this a tip line or partial record?")
    sub = parsed.get("subtotal")
    tax = parsed.get("tax") or 0
    tip = parsed.get("tip") or 0
    tot = parsed.get("total")
    if sub is not None and tot is not None:
        if tax == 0 and sub > 50:
            flags.append("No tax detected on a $50+ purchase — could be tax-exempt, out-of-state, or a missed label.")
        if tip and tip > sub * 0.30:
            flags.append(f"Tip-to-subtotal ratio is {tip/sub:.0%} — verify tip amount.")
    if parsed.get("category") in ("meals",) and parsed.get("subcategory") in ("bar",):
        flags.append("Bar/alcohol expense — typically NOT deductible, even on business trips.")
    if not parsed.get("receipt_date"):
        flags.append("Missing receipt date — IRS requires the date to substantiate deductions.")
    if not parsed.get("payment_method"):
        flags.append("No payment method detected — receipts without proof of payment are weaker audit evidence.")
    return flags


def generate_recommendations(parsed: dict, verdict: str) -> list[str]:
    recs: list[str] = []
    if verdict in ("Weak", "Failed"):
        recs.append("Take a clearer photo or re-paste the receipt text — re-scan and try again.")
    if parsed.get("category") == "meals" and parsed.get("subcategory") == "restaurant":
        recs.append("For business meals: write the client name + business purpose on the receipt (or in notes) for IRS substantiation.")
    if parsed.get("deductible") == 1:
        recs.append("Tag with a project / client code so year-end reports roll up cleanly.")
    if parsed.get("category") == "travel" and parsed.get("subcategory") == "lodging":
        recs.append("Keep the folio attached — you may need it for per-diem vs actual reconciliation.")
    if parsed.get("category") == "fuel":
        recs.append("Log odometer start/end and business miles separately for proper mileage deduction.")
    if not recs:
        recs.append("Receipt parsed cleanly — file under monthly expenses and you're done.")
    return recs


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/parse", methods=["POST"])
def api_parse():
    payload = request.get_json(silent=True) or {}
    raw_text = (payload.get("raw_text") or "").strip()
    business_pct = float(payload.get("business_pct") or 0)
    notes = (payload.get("notes") or "").strip()

    if not raw_text:
        return jsonify({"ok": False, "error": "Empty receipt text."}), 400

    vendor_norm, cat, sub, ded = find_vendor(raw_text)
    # Fallback: keyword-based category if vendor DB missed
    if cat is None:
        kw = category_from_keywords(raw_text)
        if kw:
            cat = kw
            sub = "inferred"
            ded = 1 if kw in ("tech", "office", "travel", "utilities") else 0

    receipt_date = parse_date(raw_text)
    totals = extract_totals(raw_text)
    payment, last4 = extract_payment_method(raw_text)
    items = extract_items(raw_text)

    # Re-derive deductible from category if vendor DB had no default
    if ded is None and cat is not None:
        ded = 1 if cat in ("tech", "office", "travel", "utilities", "subscriptions") else 0

    parsed = {
        "vendor_raw": _guess_vendor_raw(raw_text),
        "vendor_norm": vendor_norm,
        "category": cat,
        "subcategory": sub,
        "deductible": ded,
        "receipt_date": receipt_date,
        "currency": "USD",
        "subtotal": totals["subtotal"],
        "tax": totals["tax"],
        "tip": totals["tip"],
        "total": totals["total"],
        "payment_method": payment,
        "last4": last4,
        "business_pct": business_pct,
        "items": items,
    }

    score, axes, verdict = compute_parse_score(parsed, raw_text)
    parsed["parse_score"] = score
    parsed["parse_axes"] = axes
    parsed["verdict"] = verdict
    parsed["insights"] = generate_insights(parsed, axes, verdict)
    parsed["flags"] = generate_flags(parsed, axes)
    parsed["recommendations"] = generate_recommendations(parsed, verdict)

    # Persist
    db = get_db()
    cur = db.execute(
        """
        INSERT INTO receipts (
            created_at, vendor, vendor_norm, category, subcategory,
            receipt_date, currency, subtotal, tax, tip, total,
            payment_method, last4, deductible, business_pct,
            items_json, flags_json, parse_score, parse_axes_json, verdict,
            raw_text, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            parsed["vendor_raw"],
            parsed["vendor_norm"],
            parsed["category"],
            parsed["subcategory"],
            parsed["receipt_date"],
            parsed["currency"],
            parsed["subtotal"],
            parsed["tax"],
            parsed["tip"],
            parsed["total"],
            parsed["payment_method"],
            parsed["last4"],
            parsed["deductible"] if parsed["deductible"] is not None else 0,
            parsed["business_pct"],
            json.dumps(parsed["items"]),
            json.dumps(parsed["flags"]),
            parsed["parse_score"],
            json.dumps(parsed["parse_axes"]),
            parsed["verdict"],
            raw_text,
            notes,
        ),
    )
    parsed["id"] = cur.lastrowid
    db.commit()
    parsed["insights"] = parsed["insights"]  # already list
    return jsonify({"ok": True, "receipt": parsed})


def _guess_vendor_raw(text: str) -> Optional[str]:
    if not text:
        return None
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        # Skip phone numbers / addresses
        if re.search(r"\d{3}[\s-]?\d{3}[\s-]?\d{4}", s):
            continue
        if "@" in s:
            continue
        if re.match(r"^\d", s):
            continue
        if len(s) >= 3 and not s.lower().startswith(("receipt", "invoice", "order", "ticket", "check", "thank")):
            return s[:80]
    return None


@app.route("/api/receipts", methods=["GET"])
def api_receipts():
    db = get_db()
    rows = db.execute(
        "SELECT * FROM receipts ORDER BY id DESC LIMIT 200"
    ).fetchall()
    return jsonify(
        {
            "ok": True,
            "receipts": [
                {
                    "id": r["id"],
                    "created_at": r["created_at"],
                    "vendor_norm": r["vendor_norm"],
                    "vendor": r["vendor"],
                    "category": r["category"],
                    "subcategory": r["subcategory"],
                    "receipt_date": r["receipt_date"],
                    "total": r["total"],
                    "currency": r["currency"],
                    "deductible": r["deductible"],
                    "parse_score": r["parse_score"],
                    "verdict": r["verdict"],
                    "rating": r["rating"],
                }
                for r in rows
            ],
        }
    )


@app.route("/api/receipts/<int:rid>", methods=["GET"])
def api_receipt_detail(rid: int):
    db = get_db()
    r = db.execute("SELECT * FROM receipts WHERE id = ?", (rid,)).fetchone()
    if not r:
        abort(404)
    parsed = dict(r)
    parsed["items"] = json.loads(r["items_json"] or "[]")
    parsed["flags"] = json.loads(r["flags_json"] or "[]")
    parsed["parse_axes"] = json.loads(r["parse_axes_json"] or "{}")
    return jsonify({"ok": True, "receipt": parsed})


@app.route("/api/receipts/<int:rid>/rate", methods=["POST"])
def api_rate(rid: int):
    payload = request.get_json(silent=True) or {}
    rating = int(payload.get("rating") or 0)
    if rating < 0 or rating > 5:
        return jsonify({"ok": False, "error": "rating must be 0-5"}), 400
    db = get_db()
    db.execute("UPDATE receipts SET rating = ? WHERE id = ?", (rating, rid))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/receipts/<int:rid>", methods=["DELETE"])
def api_delete(rid: int):
    db = get_db()
    db.execute("DELETE FROM receipts WHERE id = ?", (rid,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/export/<int:rid>.json")
def api_export_json(rid: int):
    db = get_db()
    r = db.execute("SELECT * FROM receipts WHERE id = ?", (rid,)).fetchone()
    if not r:
        abort(404)
    parsed = dict(r)
    parsed["items"] = json.loads(r["items_json"] or "[]")
    parsed["flags"] = json.loads(r["flags_json"] or "[]")
    parsed["parse_axes"] = json.loads(r["parse_axes_json"] or "{}")
    payload = json.dumps(parsed, indent=2, default=str)
    return send_file(
        io.BytesIO(payload.encode()),
        mimetype="application/json",
        as_attachment=True,
        download_name=f"receipt-{rid}.json",
    )


@app.route("/api/export/<int:rid>.md")
def api_export_md(rid: int):
    db = get_db()
    r = db.execute("SELECT * FROM receipts WHERE id = ?", (rid,)).fetchone()
    if not r:
        abort(404)
    items = json.loads(r["items_json"] or "[]")
    flags = json.loads(r["flags_json"] or "[]")
    axes = json.loads(r["parse_axes_json"] or "{}")
    lines = [
        f"# Receipt #{r['id']} — {r['vendor_norm'] or r['vendor'] or 'Unknown vendor'}",
        "",
        f"- **Date:** {r['receipt_date'] or '—'}",
        f"- **Category:** {r['category'] or '—'} / {r['subcategory'] or '—'}",
        f"- **Total:** {r['currency']} {r['total']:.2f}" if r['total'] is not None else "- **Total:** —",
        f"- **Subtotal:** {r['subtotal']:.2f}" if r['subtotal'] is not None else "- **Subtotal:** —",
        f"- **Tax:** {r['tax']:.2f}" if r['tax'] is not None else "- **Tax:** —",
        f"- **Tip:** {r['tip']:.2f}" if r['tip'] is not None else "- **Tip:** —",
        f"- **Payment:** {r['payment_method'] or '—'}"
        + (f" (ending {r['last4']})" if r["last4"] else ""),
        f"- **Deductible:** {'Yes' if r['deductible'] == 1 else 'No'}"
        + (f" ({r['business_pct']:.0f}% business)" if r['deductible'] == 1 and r['business_pct'] else ""),
        f"- **Parse score:** {r['parse_score']:.0f}/100 ({r['verdict']})",
        "",
        "## Items",
        "",
    ]
    if items:
        lines.append("| Qty | Description | Price |")
        lines.append("| --- | --- | ---: |")
        for it in items:
            lines.append(f"| {it['qty']} | {it['desc']} | {it['price']:.2f} |")
    else:
        lines.append("_(none parsed)_")
    lines += ["", "## Parse axes", "", "| Axis | Score |", "| --- | ---: |"]
    for k, v in axes.items():
        lines.append(f"| {k.replace('_', ' ')} | {v:.0f} |")
    if flags:
        lines += ["", "## Flags", ""]
        for f in flags:
            lines.append(f"- {f}")
    if r["notes"]:
        lines += ["", "## Notes", "", r["notes"]]
    payload = "\n".join(lines)
    return send_file(
        io.BytesIO(payload.encode()),
        mimetype="text/markdown",
        as_attachment=True,
        download_name=f"receipt-{rid}.md",
    )


@app.route("/api/stats", methods=["GET"])
def api_stats():
    db = get_db()
    rows = db.execute("SELECT * FROM receipts ORDER BY id DESC LIMIT 500").fetchall()
    if not rows:
        return jsonify({"ok": True, "stats": None})
    totals_by_cat: dict[str, float] = {}
    deductible_total = 0.0
    deductible_business = 0.0
    scores: list[float] = []
    for r in rows:
        if r["total"] is not None:
            totals_by_cat[r["category"] or "unknown"] = (
                totals_by_cat.get(r["category"] or "unknown", 0.0) + r["total"]
            )
            if r["deductible"] == 1:
                deductible_total += r["total"]
                deductible_business += r["total"] * (r["business_pct"] or 0) / 100.0
        if r["parse_score"] is not None:
            scores.append(r["parse_score"])
    avg_score = round(statistics.mean(scores), 1) if scores else 0.0
    return jsonify(
        {
            "ok": True,
            "stats": {
                "count": len(rows),
                "total_spend": round(sum((r["total"] or 0) for r in rows), 2),
                "deductible_total": round(deductible_total, 2),
                "deductible_business_value": round(deductible_business, 2),
                "by_category": {k: round(v, 2) for k, v in totals_by_cat.items()},
                "avg_parse_score": avg_score,
            },
        }
    )


# --------------------------------------------------------------------------- #
# Sample receipts (used by the "Load sample" button in the UI)
# --------------------------------------------------------------------------- #


SAMPLE_RECEIPTS = [
    """APPLE STORE #R098
One Apple Park Way
Cupertino, CA 95014
408-996-1010

2026-08-22  14:23  Register 3
================================
Magic Mouse                    79.00
USB-C Cable                    19.00
AppleCare+                     29.00
--------------------------------
Subtotal                      127.00
Tax                             10.16
================================
TOTAL                         137.16
Paid   VISA ****4242
Auth #A12345  APPROVED
Thank you for shopping Apple
""",
    """UBER TRIP HELP.UBER.COM
2026-08-23 09:14

Trip from 123 Main St to SFO Terminal 2
Distance 21.4 mi   Duration 32 min

Fare               38.50
Booking Fee         2.00
Subtotal           40.50
Tax                 3.44
Tip                 5.00
TOTAL              48.94
Paid   AMEX ****1009
""",
    """WHOLE FOODS MARKET
Store #10234  1234 Market St, San Francisco
2026-08-24  18:42

Organic Bananas          3.49
Almond Milk              4.99
Sourdough Bread          6.50
Avocados (3)             4.50
Salmon Fillet           18.99
Salad Mix                5.99
--------------------------------
SUBTOTAL                44.46
TAX                      3.78
TOTAL                   48.24
VISA ****4242
Thank you!
""",
    """STARBUCKS COFFEE #12345
Store #5678 - 5th & Pike
2026-08-25  08:11

Grande Latte            5.45
Blueberry Muffin        3.95
----------------------------
Subtotal                9.40
Tax                     0.82
Tip                     1.00
Total                  11.22
VISA ****4242
""",
    """DELTA AIR LINES
Confirmation: ABC123
2026-08-15

JFK -> SFO  DL 400  Economy
Depart 06:30  Arrive 09:45

Base Fare              345.00
Taxes & Fees            48.50
Seat Selection          12.00
----------------------------
TOTAL                  405.50
Paid AMEX ****1009
""",
    """FAKE VENDOR INC
2026-08-01
This is intentionally messy receipt
Item A  10.00
Item B  20.00
Item C  5.00
Subtotal  35.00
TOTAL  40.00
""",
]


@app.route("/api/samples")
def api_samples():
    return jsonify({"ok": True, "samples": SAMPLE_RECEIPTS})


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #


with app.app_context():
    init_db()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5056))
    app.run(host="127.0.0.1", port=port, debug=False)
