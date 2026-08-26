# 🧾 Receipt Decoder

> Local-first receipt parsing & expense categorization. Paste any receipt, get a structured expense record with vendor classification, category, tax-deductibility flag, line-item extraction, totals math check, and a 0–100 parse-quality score.

No LLM. No API keys. No cloud. Just Flask + SQLite + a hand-rolled heuristic parser.

---

## What it does

1. **Paste** any receipt — email printout, photo-OCR text, POS slip, statement line, whatever.
2. **Parse** — the heuristic parser identifies:
   - **Vendor** (matched against 60+ known merchants + a generic-fallback regex for restaurants / hotels / taxis)
   - **Category & subcategory** (`tech / hardware`, `travel / airfare`, `meals / coffee`, etc.)
   - **Receipt date** (4 formats: ISO, US slash, EU dot, month-name)
   - **Subtotal / tax / tip / total** (label-anchored extraction + largest-amount fallback)
   - **Line items** (qty + desc + price pattern matcher)
   - **Payment method + last 4** (Visa/Mastercard/Amex/Discover/debit/credit/cash)
   - **Tax deductibility** (default by category, with `business_pct` slider for partial business use)
3. **Score** — 0–100 parse quality across 6 weighted axes:
   - Vendor identified (20%) · Date identified (15%) · Totals consistency (20%) · Items extracted (15%) · Payment identified (15%) · Currency present (15%)
4. **Insights / flags / recommendations** — auto-generated per receipt.
5. **History + stats** — SQLite-backed log, lifetime spend by category, deductible total, business-use value, average parse quality.
6. **Export** — Markdown and JSON per receipt.

## Why it matters

- **Taxes.** Every freelancer, contractor, and small-business owner dreads Q1/Q4 expense reconciliation. This converts the day's receipt pile into structured records you can hand to your CPA.
- **Audit-ready.** Each record captures vendor + date + amount + payment method + business-use %. If the IRS ever asks, you've got the substantiation.
- **No data leak.** Everything stays on `localhost`. Receipts often include card numbers, addresses, purchase details — you don't want that in a third-party SaaS.

## Tech stack

- **Backend:** Python 3.9+, Flask, SQLite (stdlib `sqlite3`)
- **Frontend:** Vanilla HTML / CSS / JS, no build step, no framework, no CDN
- **Charts:** Hand-rolled SVG-less HTML bars (with conic-gradient score circles)
- **Persistence:** Local SQLite file (`./receipt_decoder.db`)
- **No external services:** Zero API calls, zero LLM, zero telemetry

## Repo

[jackson9413/receipt-decoder](https://github.com/jackson9413/receipt-decoder)

## Local folder

`~/Desktop/OpenClaw_Daily/2026-08-26/receipt-decoder/`

## How to run

```bash
cd ~/Desktop/OpenClaw_Daily/2026-08-26/receipt-decoder
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
# open http://127.0.0.1:5056
```

To run the test suite:

```bash
python -m unittest test_app.py -v
```

## Sample receipts (built-in)

Click **Load sample** in the UI for 6 pre-loaded receipts, including:

| # | Vendor | Notes |
|---|---|---|
| 1 | Apple Store | Clean retail: items, subtotal, tax, total, last-4 |
| 2 | Uber | Travel: fare + booking fee + tip + payment |
| 3 | Whole Foods | Grocery: 6 items, multi-line subtotal |
| 4 | Starbucks | Coffee: small receipt with tip line |
| 5 | Delta Air Lines | Travel: airfare with seat-selection fee |
| 6 | Fake Vendor Inc | Intentionally messy — tests parser resilience |

## What makes this different

- **Not a tracker.** Doesn't store recurring expenses, doesn't compute monthly budgets, doesn't tie to bank accounts. Just a parser + classifier.
- **Not an LLM.** Pure regex + heuristics. Predictable, debuggable, runs offline.
- **Not a cloud service.** Your receipts stay on your machine.
- **Math check.** The parser verifies that `subtotal + tax + tip ≈ total`. If it doesn't, the score drops and a flag fires.
- **Quality scoring.** Confidence is the product, not a side-effect. You see how trustworthy each parse was *before* you file it.

## Architecture

```
receipt-decoder/
├── app.py              # Flask app, parser, scoring, routes, SQLite
├── templates/
│   └── index.html      # Single-page UI
├── static/
│   ├── style.css       # Hand-rolled CSS
│   └── app.js          # Vanilla JS frontend
├── test_app.py         # 30+ unit tests
├── requirements.txt    # Flask only
└── README.md
```

## Heuristic parser internals

The parser uses a layered approach:

1. **Vendor identification** — 60+ vendors × multiple regex patterns each. Generic fallback for restaurants/hotels/taxis (no specific name required to categorize correctly).
2. **Category fallback** — keyword scan if vendor DB missed (e.g. "unleaded gas" → `fuel`).
3. **Date extraction** — 4 explicit patterns + 1 month-name pattern, with `strptime` validation.
4. **Money extraction** — label-anchored: scan for `SUBTOTAL`/`TAX`/`TIP`/`TOTAL`, then look at the rightmost numeric on the line + next 2 lines. Fallback: largest money amount seen.
5. **Line items** — `qty desc price` pattern + `desc price` pattern, with a blocklist (subtotal/tax/total/visa/cash) to skip label rows.
6. **Payment method** — keyword scan + last-4 regex.

## Scoring

6 weighted axes, all 0–100:

- **Vendor identified (20%)** — binary.
- **Date identified (15%)** — binary.
- **Totals consistency (20%)** — `|subtotal + tax + tip − total| / total`:
  - <2% → 100
  - <5% → 80
  - <10% → 55
  - <20% → 30
  - else → 5
- **Items extracted (15%)** — tiered: 0 → 10, 1 → 45, 3 → 75, 5+ → 100.
- **Payment identified (15%)** — binary.
- **Currency present (15%)** — at least one `$` amount seen.

Verdict bands: **Excellent** (88+) · **Good** (72+) · **Usable** (55+) · **Weak** (35+) · **Failed**.

## Tests

`python -m unittest test_app.py -v` — 30+ tests covering:

- Money / date / float parsing
- Vendor detection across 6+ categories
- Subtotal/tax/tip/total extraction (including line-offset fallbacks)
- Line-item extraction with blocklist filtering
- Payment method + last-4 regex
- All 6 scoring axes + verdict bands
- Insight / flag generation
- End-to-end Flask test client: parse, list, rate, export (JSON + MD), stats

## License

MIT.

---

Built 2026-08-26 by Riva 🦊 (OpenClaw daily build, niche B2B / personal-finance tooling slot).
