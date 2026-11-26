"""Extract loan terms from credit agreement text with a free OpenRouter model.

Reads the agreements CSV, sends each agreement_text to the model whose id is in
prompt_note.md, validates the answer with LoanTerms, and writes one row per
agreement_id with a source quote for every field.

    python scripts/extract_agreements.py --dry-run      # show the prompt, no API call
    python scripts/extract_agreements.py --limit 3      # try 3 rows first
    python scripts/extract_agreements.py                # all rows
"""
import argparse
import calendar
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from pydantic import ValidationError

from jpmorgan_loan_setup_tool.loan_terms import LoanTerms

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CSV = ROOT / "jpm_new_credit_agreements_jul_nov_2026.csv"
MODEL_FILE = ROOT / "prompt_note.md"
OUT_DIR = ROOT / "output"
RAW_FILE = OUT_DIR / "raw_responses.jsonl"
OUT_FILE = OUT_DIR / "extracted_loans.csv"
API_URL = "https://openrouter.ai/api/v1/chat/completions"
ID_COL, TEXT_COL = "agreement_id", "agreement_text"

COLUMNS = [
    "agreement_id", "status", "borrower_name", "commitment_amount", "maturity_date",
    "margin_type", "flat_margin_bps", "pricing_grid", "max_leverage_ratio",
    "min_interest_coverage_ratio",
    "borrower_name_quote", "commitment_amount_quote", "maturity_date_quote",
    "margin_quote", "max_leverage_ratio_quote", "min_interest_coverage_ratio_quote",
    "errors", "quote_warnings", "model_notes",
]

SYSTEM_PROMPT = """You extract loan terms from ONE credit agreement. Read the whole text before answering: clauses can appear in any order, and a later section can change an earlier one.

Return ONLY a JSON object (no markdown fences, no commentary) shaped like this:
{
  "borrower_name": {"value": "legal name of the borrower", "quote": "verbatim passage"},
  "commitment_amount": {"value": 750000000, "quote": "verbatim passage"},
  "maturity": {
    "date": "YYYY-MM-DD or null",
    "closing_date": "YYYY-MM-DD or null",
    "months_after_closing": "whole number or null",
    "quote": "verbatim passage giving the maturity",
    "closing_date_quote": "verbatim passage giving the closing date, or null"
  },
  "margin": {
    "type": "flat or grid",
    "flat_margin_bps": "whole number, or null for a grid",
    "pricing_grid": [{"leverage_threshold": 1.50, "margin_bps": 125}],
    "quote": "verbatim passage(s) giving the margin",
    "note": "string or null"
  },
  "max_leverage_ratio": {"value": 4.00, "quote": "verbatim passage"},
  "min_interest_coverage_ratio": {"value": 2.50, "quote": "verbatim passage"},
  "review_flags": ["anything ambiguous, conflicting or assumed; empty list if none"]
}

Rules:
1. NAMES. Terms go by other names: the borrower may be "the Company" or "the Borrower"; the margin may be "Applicable Rate" or "Applicable Margin"; maturity may be "Termination Date" or "Maturity Date"; the amount may be "Commitments" or "Aggregate Principal Amount". Find them by meaning, not by label.
2. BORROWER. Take the borrower's legal name from the body of the text (the parties or preamble), never from a title, heading or caption.
3. AMOUNT. Return commitment_amount as a whole number of US dollars with no commas or symbols. Amounts may be figures, words plus figures, or in millions ("$750 million" becomes 750000000). If words and figures both appear and disagree, use the figure and add a review flag. If there are several facilities, give the total aggregate amount and add a review flag.
4. MATURITY. If the text says maturity is an anniversary of the Closing Date (or a number of years or months after it), do NOT calculate the date yourself: give closing_date and months_after_closing ("fifth anniversary" = 60, "three years after" = 36) and set date to null. If the text states a calendar date, give it as date and set closing_date and months_after_closing to null.
5. MARGIN. A flat deal has one fixed margin; a grid deal has margin levels that depend on leverage. Convert percents to whole basis points (1.75% = 175, 0.50% = 50). If margins are split by loan type, use the margin for Term SOFR / benchmark / Eurodollar-type loans, not Base Rate / ABR / Alternate Base Rate loans, and say which you used in margin.note and review_flags. If a later section replaces a pricing level (or the whole grid), use the replacement rate, not the original.
6. GRID ORIENTATION. leverage_threshold is the UPPER bound of each level: the margin applies when leverage is below that number. List levels from the lowest threshold to the highest. The top level (the one with no upper bound, such as "greater than or equal to 3.50") gets leverage_threshold 99.00. Example: "below 1.50x is 125 bps; 1.50x to below 2.50x is 150 bps; 2.50x or higher is 175 bps" becomes [{"leverage_threshold": 1.50, "margin_bps": 125}, {"leverage_threshold": 2.50, "margin_bps": 150}, {"leverage_threshold": 99.00, "margin_bps": 175}]. Never collapse a grid into one number.
7. COVENANTS. max_leverage_ratio is the highest leverage ratio permitted (for example "shall not exceed 4.00 to 1.00" gives 4.00). min_interest_coverage_ratio is the lowest interest coverage ratio permitted. Use two decimals. If the agreement has no such covenant, set value and quote to null. If a level changes over time, use the initial level and add a review flag.
8. QUOTES. Every quote must be copied exactly, character for character, from the text: no paraphrase, no ellipses, no edits. A quote may be one string or a list of strings. Keep each under about 60 words.
9. Do not guess. If a value is not in the text, use null and add a review flag."""


def read_rows(path):
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        cols = reader.fieldnames or []
        missing = [c for c in (ID_COL, TEXT_COL) if c not in cols]
        if missing:
            sys.exit(f"CSV is missing column(s) {missing}. Columns found: {cols}")
        return list(reader)


def load_cache():
    cache = {}
    if RAW_FILE.exists():
        for line in RAW_FILE.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                cache[rec["agreement_id"]] = rec["content"]
    return cache


def save_cache(agreement_id, model, content):
    OUT_DIR.mkdir(exist_ok=True)
    with open(RAW_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps({"agreement_id": agreement_id, "model": model, "content": content}) + "\n")


def call_model(model, key, text, max_tokens, retries=5):
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "AGREEMENT TEXT:\n<<<\n" + text + "\n>>>"},
        ],
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    wait = 10
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                wait = int(e.headers.get("Retry-After") or wait)
                print(f"    HTTP {e.code}, waiting {wait}s (try {attempt}/{retries})")
                time.sleep(wait)
                wait = min(wait * 2, 120)
                continue
            raise RuntimeError(f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}")
        except urllib.error.URLError as e:
            if attempt < retries:
                print(f"    network error, waiting {wait}s (try {attempt}/{retries})")
                time.sleep(wait)
                wait = min(wait * 2, 120)
                continue
            raise RuntimeError(f"network error: {e.reason}")
        if "error" in data:
            raise RuntimeError(f"API error: {str(data['error'])[:300]}")
        choice = data["choices"][0]
        content = choice["message"].get("content")
        if not content:
            raise RuntimeError(
                f"empty reply (finish_reason={choice.get('finish_reason')}); try a larger --max-tokens"
            )
        return content
    raise RuntimeError("retries exhausted")


def parse_json(content):
    s = content.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in reply")
    return json.loads(s[start:end + 1], parse_float=Decimal)


def add_months(d, months):
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day), day != d.day


def resolve_maturity(m):
    """Return (ISO date string or None, note). Anniversary dates are computed here, not by the model."""
    closing, months = m.get("closing_date"), m.get("months_after_closing")
    if closing and months not in (None, ""):
        try:
            result, adjusted = add_months(date.fromisoformat(str(closing)), int(months))
        except (ValueError, TypeError):
            return None, f"could not compute maturity from closing_date={closing}, months={months}"
        note = f"computed: closing {closing} + {months} months"
        if adjusted:
            note += " (day adjusted to month end)"
        return result.isoformat(), note
    if m.get("date"):
        return str(m["date"]), ""
    return None, "no maturity date found"


def norm(s):
    s = str(s).replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    s = s.replace("\u2013", "-").replace("\u2014", "-")
    return re.sub(r"\s+", " ", s).strip().lower()


def quote_text(q):
    if q is None:
        return ""
    return " | ".join(str(x) for x in q) if isinstance(q, list) else str(q)


def check_quotes(text, quotes):
    haystack, warnings = norm(text), []
    for field, q in quotes.items():
        if q is None or q == "" or q == []:
            continue
        for part in (q if isinstance(q, list) else [q]):
            if norm(part) not in haystack:
                warnings.append(f"{field}: quote not found verbatim")
                break
    return warnings


def cell(v):
    if v is None:
        return ""
    if isinstance(v, Decimal):
        return f"{v:.2f}" if -v.as_tuple().exponent <= 2 else str(v)
    if isinstance(v, list):
        return grid_json(v)
    return str(v)


def grid_json(tiers):
    try:
        parts = [
            f'{{"leverage_threshold": {cell(t["leverage_threshold"])}, "margin_bps": {t["margin_bps"]}}}'
            for t in tiers
        ]
        return "[" + ", ".join(parts) + "]"
    except Exception:
        return json.dumps(tiers, default=str)


def build_record(agreement_id, text, data):
    b = data.get("borrower_name") or {}
    c = data.get("commitment_amount") or {}
    mat = data.get("maturity") or {}
    mg = data.get("margin") or {}
    lev = data.get("max_leverage_ratio") or {}
    icr = data.get("min_interest_coverage_ratio") or {}

    maturity, mat_note = resolve_maturity(mat)
    grid = mg.get("pricing_grid") or None  # empty list means "no grid"
    flat = mg.get("flat_margin_bps")
    flat = None if flat in ("", None) else flat

    values = {
        "agreement_id": agreement_id,
        "borrower_name": b.get("value"),
        "commitment_amount": c.get("value"),
        "maturity_date": maturity,
        "margin_type": mg.get("type"),
        "flat_margin_bps": flat,
        "pricing_grid": grid,
        "max_leverage_ratio": lev.get("value"),
        "min_interest_coverage_ratio": icr.get("value"),
    }
    quotes = {
        "borrower_name": b.get("quote"),
        "commitment_amount": c.get("quote"),
        "maturity_date": mat.get("quote"),
        "closing_date": mat.get("closing_date_quote"),
        "margin": mg.get("quote"),
        "max_leverage_ratio": lev.get("quote"),
        "min_interest_coverage_ratio": icr.get("quote"),
    }

    warnings = check_quotes(text, quotes)
    name, name_q = values["borrower_name"], quote_text(quotes["borrower_name"])
    if name and norm(name) not in norm(name_q):
        warnings.append("borrower_name: value not inside its quote")

    errors = ""
    try:
        LoanTerms(**values)
        status = "valid"
    except ValidationError as e:
        status = "invalid"
        errors = "; ".join(f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors())

    notes = [mat_note] if mat_note else []
    if mg.get("note"):
        notes.append(f"margin: {mg['note']}")
    notes.extend(str(x) for x in (data.get("review_flags") or []))

    maturity_q = quote_text(quotes["maturity_date"])
    if quotes["closing_date"]:
        maturity_q += " | " + quote_text(quotes["closing_date"])

    record = {k: "" for k in COLUMNS}
    record.update({
        "agreement_id": agreement_id,
        "status": status,
        "borrower_name": cell(values["borrower_name"]),
        "commitment_amount": cell(values["commitment_amount"]),
        "maturity_date": cell(maturity),
        "margin_type": cell(values["margin_type"]),
        "flat_margin_bps": cell(flat),
        "pricing_grid": cell(grid),
        "max_leverage_ratio": cell(values["max_leverage_ratio"]),
        "min_interest_coverage_ratio": cell(values["min_interest_coverage_ratio"]),
        "borrower_name_quote": name_q,
        "commitment_amount_quote": quote_text(quotes["commitment_amount"]),
        "maturity_date_quote": maturity_q,
        "margin_quote": quote_text(quotes["margin"]),
        "max_leverage_ratio_quote": quote_text(quotes["max_leverage_ratio"]),
        "min_interest_coverage_ratio_quote": quote_text(quotes["min_interest_coverage_ratio"]),
        "errors": errors,
        "quote_warnings": "; ".join(warnings),
        "model_notes": " || ".join(notes),
    })
    return record


def failure_record(agreement_id, status, message):
    record = {k: "" for k in COLUMNS}
    record.update({"agreement_id": agreement_id, "status": status, "errors": message})
    return record


def write_output(records):
    OUT_DIR.mkdir(exist_ok=True)
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(records)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default=str(DEFAULT_CSV))
    ap.add_argument("--model", help="override the model id in prompt_note.md")
    ap.add_argument("--limit", type=int, help="only process the first N rows")
    ap.add_argument("--max-tokens", type=int, default=6000)
    ap.add_argument("--sleep", type=float, default=3.0, help="seconds between API calls")
    ap.add_argument("--dry-run", action="store_true", help="show what would be sent; no API call")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    model = args.model or MODEL_FILE.read_text(encoding="utf-8").strip()
    key = os.environ.get("OPENROUTER_API_KEY")
    rows = read_rows(args.csv)
    if args.limit:
        rows = rows[: args.limit]

    if args.dry_run:
        print(f"Model: {model}")
        print(f"Key loaded: {'yes' if key else 'NO'} | Rows to process: {len(rows)}")
        print(f"System prompt: {len(SYSTEM_PROMPT)} characters")
        longest = max(len(r[TEXT_COL]) for r in rows)
        print(f"Longest agreement_text: {longest} characters (about {longest // 4} tokens)")
        print("\nFirst agreement, first 300 characters of what would be sent:\n")
        print(rows[0][TEXT_COL][:300])
        return
    if not key:
        sys.exit("OPENROUTER_API_KEY not found in .env. Run from the repo root.")

    cache = load_cache()
    records, seen = [], set()
    try:
        for i, row in enumerate(rows, start=1):
            aid = row[ID_COL].strip()
            if aid in seen:
                print(f"[{i}/{len(rows)}] {aid}: duplicate agreement_id, skipped")
                continue
            seen.add(aid)
            text = row[TEXT_COL]
            content = cache.get(aid)
            fresh = content is None
            try:
                if fresh:
                    content = call_model(model, key, text, args.max_tokens)
                data = parse_json(content)
            except (RuntimeError, ValueError, json.JSONDecodeError) as e:
                print(f"[{i}/{len(rows)}] {aid}: FAILED - {e}")
                records.append(failure_record(aid, "api_error" if fresh and content is None else "parse_error", str(e)))
                continue
            if fresh:
                save_cache(aid, model, content)
            rec = build_record(aid, text, data)
            records.append(rec)
            print(f"[{i}/{len(rows)}] {aid}: {rec['status']}" + (" (cached)" if not fresh else ""))
            if fresh and i < len(rows):
                time.sleep(args.sleep)
    finally:
        write_output(records)

    ok = sum(r["status"] == "valid" for r in records)
    warned = sum(bool(r["quote_warnings"]) for r in records)
    print(f"\n{ok} of {len(rows)} rows passed the LoanTerms model.")
    print(f"{warned} row(s) have quotes not found verbatim; {sum(bool(r['model_notes']) for r in records)} have model notes to review.")
    print(f"Saved: {OUT_FILE}")


if __name__ == "__main__":
    main()
