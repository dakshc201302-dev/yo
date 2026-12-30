#!/usr/bin/env python3
"""
24/7 Quick-Commerce Protein Deal Sniper (GitHub Actions Edition).

Tracks ONLY High-Protein Paneer, Tofu, and Chicken across:
Blinkit, Flipkart Minutes, BigBasket, Swiggy Instamart, and Zepto.

Designed to talk to a local instance of krabhi4/compare-quick-commerce-prices
(auto-discovering its OpenAPI request fields + recursively parsing grouped
store results, with a read-only SQLite fallback).

Python 3.10+ standard library only.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import re
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Configuration Defaults
# ---------------------------------------------------------------------------

DEFAULT_QUERIES = ("high protein paneer", "tofu", "chicken")
DEFAULT_WINDOW_DAYS = 21
DEFAULT_MIN_HISTORY_POINTS = 5
DEFAULT_COOLDOWN_HOURS = 6.0
DEFAULT_RE_ALERT_DROP_PCT = 10.0
DEFAULT_COLD_START_MRP_OFF_PCT = 50.0

TARGET_STORES: dict[str, str] = {
    "blinkit": "Blinkit",
    "flipkart minutes": "Flipkart Minutes",
    "flipkart_minutes": "Flipkart Minutes",
    "flipkartminutes": "Flipkart Minutes",
    "minutes": "Flipkart Minutes",
    "flipkart": "Flipkart Minutes",
    "bigbasket": "BigBasket",
    "bigbasket now": "BigBasket",
    "bigbasket_now": "BigBasket",
    "bb now": "BigBasket",
    "bbnow": "BigBasket",
    "bb_now": "BigBasket",
    "big basket": "BigBasket",
    "instamart": "Swiggy Instamart",
    "swiggy instamart": "Swiggy Instamart",
    "swiggy_instamart": "Swiggy Instamart",
    "swiggy": "Swiggy Instamart",
    "zepto": "Zepto",
}


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SniperRule:
    canonical_id: str
    label: str
    match_re: re.Pattern[str]
    exclude_re: Optional[re.Pattern[str]]
    unit_basis: str
    protein_per_100_base: float
    steal_cost_per_g: float
    sanity_max_cost_per_g: float
    min_discount_vs_median_pct: float


@dataclass(frozen=True)
class PriceSnapshot:
    store: str
    sku_id: str
    product_name: str
    pack_text: str
    price: float
    mrp: Optional[float]
    in_stock: bool
    url: str
    observed_at: int


@dataclass(frozen=True)
class StealAlert:
    snapshot: PriceSnapshot
    rule: SniperRule
    protein_g: float
    cost_per_g: float
    median_price: Optional[float]
    history_points: int
    discount_vs_median_pct: Optional[float]
    mrp_discount_pct: Optional[float]
    reasons: tuple[str, ...]
    override_note: Optional[str] = None


# ---------------------------------------------------------------------------
# Pack-Size & Protein Parsing
# ---------------------------------------------------------------------------

UNIT_TO_BASE: dict[str, tuple[str, float]] = {
    "g": ("g", 1.0),
    "gm": ("g", 1.0),
    "gms": ("g", 1.0),
    "gram": ("g", 1.0),
    "grams": ("g", 1.0),
    "kg": ("g", 1000.0),
}
_UNIT_ALT = r"kg|g|gm|gms|grams?"

PROTEIN_CLAIM_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s*(?:g|gm|gms|grams?)\s*(?:of\s*)?protein\b"
    r"|\bprotein\s*(?:of\s*)?\d+(?:\.\d+)?\s*(?:g|gm|gms|grams?)\b)",
    re.IGNORECASE,
)
PER_100_RE = re.compile(r"\b(?:per|/)\s*100\s*g\b", re.IGNORECASE)
MULTIPACK_RE_1 = re.compile(rf"\b(\d+)\s*[x×]\s*(\d+(?:\.\d+)?)\s*({_UNIT_ALT})\b", re.I)
MULTIPACK_RE_2 = re.compile(rf"\b(\d+(?:\.\d+)?)\s*({_UNIT_ALT})\s*[x×]\s*(\d+)\b", re.I)
SINGLE_UNIT_RE = re.compile(rf"\b(\d+(?:\.\d+)?)\s*({_UNIT_ALT})\b", re.I)


def extract_grams(text: str) -> Optional[float]:
    if not text:
        return None
    cleaned = PER_100_RE.sub(" ", PROTEIN_CLAIM_RE.sub(" ", text))

    for pattern, order in ((MULTIPACK_RE_1, "c_a_u"), (MULTIPACK_RE_2, "a_u_c")):
        m = pattern.search(cleaned)
        if m:
            if order == "c_a_u":
                count, val, unit = int(m.group(1)), float(m.group(2)), m.group(3)
            else:
                val, unit, count = float(m.group(1)), m.group(2), int(m.group(3))
            _, mult = UNIT_TO_BASE[unit.lower()]
            grams = count * val * mult
            if 50.0 <= grams <= 5000.0:
                return grams

    m = SINGLE_UNIT_RE.search(cleaned)
    if m:
        val, unit = float(m.group(1)), m.group(2)
        _, mult = UNIT_TO_BASE[unit.lower()]
        grams = val * mult
        if 50.0 <= grams <= 5000.0:
            return grams
    return None


def estimate_protein_g(rule: SniperRule, pack_text: str, product_name: str) -> Optional[float]:
    grams = extract_grams(pack_text) or extract_grams(product_name)
    if grams is None:
        return None
    return (grams / 100.0) * rule.protein_per_100_base


def normalize_store(raw_store: str) -> Optional[str]:
    if not raw_store:
        return None
    key = re.sub(r"[\s\-]+", " ", str(raw_store).strip().lower())
    return TARGET_STORES.get(key)


# ---------------------------------------------------------------------------
# Catalog Loading
# ---------------------------------------------------------------------------


def load_rules(path: Path) -> list[SniperRule]:
    rules: list[SniperRule] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if str(row.get("active", "1")).strip().lower() not in ("1", "true", "yes"):
                continue
            excl = (row.get("exclude_regex") or "").strip()
            rules.append(
                SniperRule(
                    canonical_id=row["canonical_id"].strip(),
                    label=row["label"].strip(),
                    match_re=re.compile(row["match_regex"].strip(), re.IGNORECASE),
                    exclude_re=re.compile(excl, re.IGNORECASE) if excl else None,
                    unit_basis=row["unit_basis"].strip().lower(),
                    protein_per_100_base=float(row["protein_per_100_base"]),
                    steal_cost_per_g=float(row["steal_cost_per_g"]),
                    sanity_max_cost_per_g=float(row["sanity_max_cost_per_g"]),
                    min_discount_vs_median_pct=float(row["min_discount_vs_median_pct"]),
                )
            )
    return rules


def match_rule(product_name: str, rules: list[SniperRule]) -> Optional[SniperRule]:
    for rule in rules:
        if not rule.match_re.search(product_name):
            continue
        if rule.exclude_re and rule.exclude_re.search(product_name):
            continue
        return rule
    return None


# ---------------------------------------------------------------------------
# SQLite Storage (Public-Safe: Stores Only Grocery Prices, Zero Secrets)
# ---------------------------------------------------------------------------


class SniperDB:
    def __init__(self, db_path: str | Path) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    observed_at INTEGER NOT NULL,
                    store TEXT NOT NULL,
                    sku_id TEXT NOT NULL,
                    canonical_id TEXT NOT NULL,
                    product_name TEXT NOT NULL,
                    pack_text TEXT,
                    price REAL NOT NULL,
                    mrp REAL,
                    in_stock INTEGER NOT NULL,
                    protein_g REAL,
                    cost_per_g REAL,
                    url TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_snap_lookup
                    ON snapshots (store, sku_id, observed_at);

                CREATE TABLE IF NOT EXISTS alert_log (
                    dedup_key TEXT PRIMARY KEY,
                    last_alert_at INTEGER NOT NULL,
                    last_alert_price REAL NOT NULL
                );
                """
            )

    def prune_old(self, keep_days: int = 35) -> None:
        cutoff = int(time.time()) - keep_days * 86400
        with self.conn:
            self.conn.execute("DELETE FROM snapshots WHERE observed_at < ?", (cutoff,))

    def get_prior_prices(self, store: str, sku_id: str, window_days: int, before_ts: int) -> list[float]:
        cutoff = before_ts - window_days * 86400
        rows = self.conn.execute(
            """
            SELECT price FROM snapshots
            WHERE store = ? AND sku_id = ? AND in_stock = 1
              AND observed_at >= ? AND observed_at < ?
            """,
            (store, sku_id, cutoff, before_ts),
        ).fetchall()
        return [float(r["price"]) for r in rows]

    def record(
        self,
        snap: PriceSnapshot,
        canonical_id: str,
        protein_g: Optional[float],
        cost_per_g: Optional[float],
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO snapshots (
                    observed_at, store, sku_id, canonical_id, product_name,
                    pack_text, price, mrp, in_stock, protein_g, cost_per_g, url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snap.observed_at,
                    snap.store,
                    snap.sku_id,
                    canonical_id,
                    snap.product_name,
                    snap.pack_text,
                    snap.price,
                    snap.mrp,
                    1 if snap.in_stock else 0,
                    protein_g,
                    cost_per_g,
                    snap.url,
                ),
            )

    def allow_alert(
        self,
        dedup_key: str,
        price: float,
        now_ts: int,
        cooldown_hours: float,
        re_alert_drop_pct: float,
    ) -> tuple[bool, Optional[str]]:
        row = self.conn.execute(
            "SELECT last_alert_at, last_alert_price FROM alert_log WHERE dedup_key = ?",
            (dedup_key,),
        ).fetchone()
        if row is None:
            return True, None
        if now_ts - int(row["last_alert_at"]) >= cooldown_hours * 3600:
            return True, None
        last_price = float(row["last_alert_price"])
        if price <= last_price * (1.0 - re_alert_drop_pct / 100.0):
            extra = (last_price - price) / last_price * 100.0
            return True, f"Dropped another -{extra:.0f}% (was ₹{last_price:.0f})"
        return False, None

    def mark_sent(self, dedup_key: str, sent_at: int, price: float) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO alert_log (dedup_key, last_alert_at, last_alert_price)
                VALUES (?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET
                    last_alert_at = excluded.last_alert_at,
                    last_alert_price = excluded.last_alert_price
                """,
                (dedup_key, sent_at, price),
            )

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------------------
# Strict Sniper Scoring Engine
# ---------------------------------------------------------------------------


def evaluate_sniper(
    snap: PriceSnapshot,
    rule: SniperRule,
    db: SniperDB,
    window_days: int = DEFAULT_WINDOW_DAYS,
    min_history: int = DEFAULT_MIN_HISTORY_POINTS,
    cold_start_mrp_pct: float = DEFAULT_COLD_START_MRP_OFF_PCT,
) -> tuple[Optional[float], Optional[float], Optional[StealAlert]]:
    protein_g = estimate_protein_g(rule, snap.pack_text, snap.product_name)
    if not protein_g or protein_g <= 0 or snap.price <= 0:
        return protein_g, None, None

    cost_per_g = snap.price / protein_g
    if not snap.in_stock:
        return protein_g, cost_per_g, None

    prior = db.get_prior_prices(snap.store, snap.sku_id, window_days, before_ts=snap.observed_at)
    median_price = statistics.median(prior) if len(prior) >= min_history else None
    disc_vs_median = (
        ((median_price - snap.price) / median_price * 100.0)
        if (median_price and median_price > 0)
        else None
    )
    mrp_disc = (
        ((snap.mrp - snap.price) / snap.mrp * 100.0)
        if (snap.mrp and snap.mrp > snap.price)
        else None
    )

    reasons: list[str] = []
    # Trigger 1: Ultra-low ₹/g protein steal
    if cost_per_g <= rule.steal_cost_per_g:
        reasons.append(f"STEAL RATE ≤ ₹{rule.steal_cost_per_g:.2f}/g")

    # Trigger 2: Huge real markdown vs rolling median (guarded by sanity cap)
    if (
        disc_vs_median is not None
        and disc_vs_median >= rule.min_discount_vs_median_pct
        and cost_per_g <= rule.sanity_max_cost_per_g
    ):
        reasons.append(f"-{disc_vs_median:.0f}% vs {window_days}d median")

    # Trigger 3: Cold-start fallback (only before enough history exists, guarded by sanity cap)
    if (
        median_price is None
        and mrp_disc is not None
        and mrp_disc >= cold_start_mrp_pct
        and cost_per_g <= rule.sanity_max_cost_per_g
    ):
        reasons.append(f"-{mrp_disc:.0f}% off MRP (cold-start)")

    if not reasons:
        return protein_g, cost_per_g, None

    return (
        protein_g,
        cost_per_g,
        StealAlert(
            snapshot=snap,
            rule=rule,
            protein_g=protein_g,
            cost_per_g=cost_per_g,
            median_price=median_price,
            history_points=len(prior),
            discount_vs_median_pct=disc_vs_median,
            mrp_discount_pct=mrp_disc,
            reasons=tuple(reasons),
        ),
    )


# ---------------------------------------------------------------------------
# Telegram Notifier
# ---------------------------------------------------------------------------


def format_alert(deal: StealAlert) -> str:
    s = deal.snapshot
    esc = html.escape
    price_str = f"<b>₹{s.price:.0f}</b>"
    if s.mrp and s.mrp > s.price and deal.mrp_discount_pct is not None:
        price_str += f"  <s>₹{s.mrp:.0f}</s> (<b>{deal.mrp_discount_pct:.0f}% OFF</b>)"

    lines = [
        f"🚨 <b>STEAL ALERT — {esc(s.store)}</b>",
        f"<b>{esc(s.product_name)}</b>" + (f" ({esc(s.pack_text)})" if s.pack_text else ""),
        price_str,
        f"Protein: ~{deal.protein_g:.0f}g  →  <b>₹{deal.cost_per_g:.2f}/g</b>",
    ]
    if deal.median_price is not None and deal.discount_vs_median_pct is not None:
        lines.append(
            f"Usual price: ₹{deal.median_price:.0f}  (<b>-{deal.discount_vs_median_pct:.0f}%</b>)"
        )
    lines.append(f"Why: {esc(' | '.join(deal.reasons))}")
    if deal.override_note:
        lines.append(f"⚡ <i>{esc(deal.override_note)}</i>")
    if s.url.startswith(("https://", "http://")):
        lines.append(
            f'👉 <a href="{html.escape(s.url, quote=True)}">BUY NOW ON {esc(s.store.upper())}</a>'
        )
    return "\n".join(lines)


class TelegramSniper:
    def __init__(self, token: str = "", chat_id: str = "", dry_run: bool = False) -> None:
        self.token = token.strip()
        self.chat_id = chat_id.strip()
        self.dry_run = dry_run or not (self.token and self.chat_id)

    def send_raw_html(self, message_html: str) -> bool:
        if self.dry_run:
            plain = html.unescape(re.sub(r"<[^>]+>", "", message_html))
            print("\n=== [DRY-RUN TELEGRAM] ===\n" + plain + "\n==========================")
            return True

        payload = json.dumps(
            {
                "chat_id": self.chat_id,
                "text": message_html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "disable_notification": False,
            }
        ).encode("utf-8")

        for attempt in range(2):
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return bool(json.loads(resp.read().decode("utf-8")).get("ok"))
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt == 0:
                    time.sleep(2)
                    continue
                print(f"[ERROR] Telegram HTTP {exc.code}", file=sys.stderr)
                return False
            except (urllib.error.URLError, ValueError) as exc:
                print(f"[ERROR] Telegram send failed: {exc}", file=sys.stderr)
                return False
        return False

    def send(self, deal: StealAlert) -> bool:
        return self.send_raw_html(format_alert(deal))


# ---------------------------------------------------------------------------
# Auto-Discovering Client for krabhi4/compare-quick-commerce-prices
# ---------------------------------------------------------------------------


def _http_json(
    url: str,
    method: str = "GET",
    payload: Optional[dict[str, Any]] = None,
    timeout: int = 90,
) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _resolve_schema(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        ref_path = schema["$ref"].lstrip("#/").split("/")
        node: Any = spec
        for part in ref_path:
            node = node.get(part, {})
        return node if isinstance(node, dict) else {}
    return schema


def _endpoint_body_props(spec: dict[str, Any], path: str, method: str = "post") -> set[str]:
    try:
        op = spec.get("paths", {}).get(path, {}).get(method.lower(), {})
        schema = (
            op.get("requestBody", {})
            .get("content", {})
            .get("application/json", {})
            .get("schema", {})
        )
        resolved = _resolve_schema(spec, schema)
        props = resolved.get("properties", {})
        return set(props.keys()) if isinstance(props, dict) else set()
    except Exception:
        return set()


def _endpoint_query_params(spec: dict[str, Any], path: str, method: str = "post") -> set[str]:
    try:
        op = spec.get("paths", {}).get(path, {}).get(method.lower(), {})
        params = op.get("parameters", [])
        return {p.get("name") for p in params if isinstance(p, dict) and p.get("in") == "query"}
    except Exception:
        return set()


def wait_for_backend(base_url: str, max_wait_sec: int = 45) -> dict[str, Any]:
    deadline = time.time() + max_wait_sec
    last_err: Any = None
    while time.time() < deadline:
        try:
            _http_json(f"{base_url.rstrip('/')}/health", timeout=5)
            try:
                return _http_json(f"{base_url.rstrip('/')}/openapi.json", timeout=10)
            except Exception:
                return {}
        except Exception as exc:
            last_err = exc
            time.sleep(1.5)
    raise RuntimeError(f"Backend did not become healthy at {base_url}: {last_err}")


def set_backend_location(base_url: str, spec: dict[str, Any], pincode: str) -> None:
    if not pincode:
        return
    base = base_url.rstrip("/")
    props = _endpoint_body_props(spec, "/location", "post")
    candidates: list[dict[str, Any]] = []
    if "pin" in props:
        candidates.append({"pin": pincode})
    elif "pincode" in props:
        candidates.append({"pincode": pincode})
    else:
        candidates.extend([{"pin": pincode}, {"pincode": pincode}])

    for body in candidates:
        try:
            _http_json(f"{base}/location", method="POST", payload=body, timeout=30)
            print("[INFO] Location configured on local scraper backend.")
            return
        except Exception as exc:
            print(f"[WARN] /location attempt with keys {list(body.keys())} failed: {exc}")


def query_backend_search(
    base_url: str, spec: dict[str, Any], query: str, pincode: str
) -> list[PriceSnapshot]:
    base = base_url.rstrip("/")
    body_props = _endpoint_body_props(spec, "/search", "post")
    q_params = _endpoint_query_params(spec, "/search", "post")

    # Build the most likely payload using FastAPI's live OpenAPI schema
    query_key = next((k for k in ("query", "q", "term", "keyword", "name") if k in body_props), "query")
    payload: dict[str, Any] = {query_key: query}
    if pincode:
        if "pin" in body_props:
            payload["pin"] = pincode
        elif "pincode" in body_props:
            payload["pincode"] = pincode

    url = f"{base}/search"
    if not body_props and q_params:
        qk = next((k for k in ("q", "query", "term", "name") if k in q_params), "q")
        url = f"{base}/search?{qk}={urllib.request.quote(query)}"
        if pincode and ("pin" in q_params or "pincode" in q_params):
            pk = "pin" if "pin" in q_params else "pincode"
            url += f"&{pk}={urllib.request.quote(pincode)}"
        payload = {}

    try:
        data = _http_json(url, method="POST", payload=payload, timeout=120)
        return extract_snapshots_from_payload(data)
    except urllib.error.HTTPError as exc:
        # Fallback if POST /search expects a different query key
        if exc.code == 422:
            for alt_key in ("q", "query", "term", "name"):
                if alt_key == query_key:
                    continue
                alt_body = {alt_key: query}
                if pincode:
                    alt_body["pin"] = pincode
                try:
                    data = _http_json(f"{base}/search", method="POST", payload=alt_body, timeout=120)
                    return extract_snapshots_from_payload(data)
                except Exception:
                    continue
        print(f"[WARN] /search failed for '{query}': HTTP {exc.code}", file=sys.stderr)
        return []
    except Exception as exc:
        print(f"[WARN] /search failed for '{query}': {exc}", file=sys.stderr)
        return []


# ---------------------------------------------------------------------------
# Recursive Extractor (Handles Flat Lists, Grouped Offers, or Store-Keyed Dicts)
# ---------------------------------------------------------------------------


def _pick(d: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] is not None and d[k] != "":
            return d[k]
    return default


def _money(val: Any) -> Optional[float]:
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[₹,\s]", "", str(val))
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_bool(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    s = str(val).strip().lower()
    if s in ("0", "false", "no", "out_of_stock", "out of stock", "oos", "unavailable"):
        return False
    if s in ("1", "true", "yes", "in_stock", "in stock", "available"):
        return True
    return default


def _parse_epoch(val: Any) -> int:
    if val is None:
        return int(time.time())
    if isinstance(val, (int, float)):
        return int(val / 1000) if val > 1e11 else int(val)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())
    except ValueError:
        return int(time.time())


def extract_snapshots_from_payload(payload: Any) -> list[PriceSnapshot]:
    found: list[PriceSnapshot] = []
    seen_keys: set[tuple[str, str, float]] = set()

    def walk(node: Any, ctx: dict[str, Any]) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, ctx)
            return
        if not isinstance(node, dict):
            return

        # Inherit parent product metadata (useful when stores are nested inside a product group)
        local_name = _pick(node, "product_name", "name", "title", "canonical_name") or ctx.get("name", "")
        local_brand = _pick(node, "brand") or ctx.get("brand", "")
        local_pack = _pick(node, "pack_text", "unit", "quantity", "weight", "size", "pack_size") or ctx.get("pack", "")
        local_store_raw = _pick(node, "store", "platform", "app", "source", "merchant") or ctx.get("store", "")
        local_store = normalize_store(str(local_store_raw)) if local_store_raw else None

        price = _money(_pick(node, "price", "selling_price", "offer_price", "current_price", "sp"))
        if local_store and price and price > 0 and local_name:
            full_name = str(local_name).strip()
            if local_brand and str(local_brand).lower() not in full_name.lower():
                full_name = f"{str(local_brand).strip()} {full_name}"

            pack_str = str(local_pack).strip()
            sku = _pick(node, "sku_id", "product_id", "variant_id", "item_id", "id")
            if not sku:
                sku = hashlib.sha1(
                    f"{local_store}|{full_name.lower()}|{pack_str.lower()}".encode()
                ).hexdigest()[:12]

            oos_flag = node.get("out_of_stock")
            if oos_flag is not None:
                in_stock = not _parse_bool(oos_flag, default=False)
            else:
                in_stock = _parse_bool(
                    _pick(node, "in_stock", "available", "is_available", "stock_available"),
                    default=True,
                )

            snap = PriceSnapshot(
                store=local_store,
                sku_id=str(sku).strip(),
                product_name=full_name,
                pack_text=pack_str,
                price=price,
                mrp=_money(_pick(node, "mrp", "original_price", "list_price")),
                in_stock=in_stock,
                url=str(_pick(node, "url", "link", "product_url", "deep_link", default="")).strip(),
                observed_at=_parse_epoch(_pick(node, "observed_at", "timestamp", "created_at", "fetched_at")),
            )
            dedup = (snap.store, snap.sku_id, snap.price)
            if dedup not in seen_keys:
                seen_keys.add(dedup)
                found.append(snap)

        child_ctx = {
            "name": local_name,
            "brand": local_brand,
            "pack": local_pack,
            "store": local_store or ctx.get("store", ""),
        }
        for key, val in node.items():
            if isinstance(val, (dict, list)):
                key_store = normalize_store(str(key))
                next_ctx = {**child_ctx, "store": key_store} if key_store else child_ctx
                walk(val, next_ctx)

    walk(payload, {})
    return found


def fallback_read_scraper_sqlite(data_dir: Path, since_sec: int = 900) -> list[PriceSnapshot]:
    """Read-only fallback if /search returns an unexpected format."""
    if not data_dir.exists():
        return []
    snaps: list[PriceSnapshot] = []
    for db_file in data_dir.glob("*.db"):
        try:
            conn = sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            tables = [
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            ]
            for tbl in tables:
                cols = {r[1].lower() for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
                if {"store", "price"}.issubset(cols) and (cols & {"name", "product_name", "title"}):
                    rows = conn.execute(f'SELECT * FROM "{tbl}" ORDER BY rowid DESC LIMIT 300').fetchall()
                    now = int(time.time())
                    for row in rows:
                        d = dict(row)
                        extracted = extract_snapshots_from_payload(d)
                        for s in extracted:
                            if abs(now - s.observed_at) <= since_sec or s.observed_at == now:
                                snaps.append(s)
            conn.close()
        except Exception:
            continue
    return snaps


# ---------------------------------------------------------------------------
# Processing Pipeline
# ---------------------------------------------------------------------------


def process_batch(
    snapshots: list[PriceSnapshot],
    rules: list[SniperRule],
    db: SniperDB,
    notifier: TelegramSniper,
    cooldown_hours: float = DEFAULT_COOLDOWN_HOURS,
    lock_on_dry_run: bool = False,
) -> tuple[dict[str, int], dict[str, tuple[float, PriceSnapshot]]]:
    stats = {"raw": len(snapshots), "matched": 0, "alerts": 0, "skipped_normal": 0, "cooldown": 0}
    best_by_category: dict[str, tuple[float, PriceSnapshot]] = {}

    for snap in sorted(snapshots, key=lambda x: x.observed_at):
        rule = match_rule(snap.product_name, rules)
        if not rule:
            continue
        stats["matched"] += 1
        protein_g, cost_per_g, deal = evaluate_sniper(snap, rule, db)
        db.record(snap, rule.canonical_id, protein_g, cost_per_g)

        if snap.in_stock and cost_per_g is not None:
            prev = best_by_category.get(rule.label)
            if prev is None or cost_per_g < prev[0]:
                best_by_category[rule.label] = (cost_per_g, snap)

        if not deal:
            stats["skipped_normal"] += 1
            continue

        key = f"{snap.store.lower()}:{snap.sku_id}"
        ok, note = db.allow_alert(
            key, snap.price, snap.observed_at, cooldown_hours, DEFAULT_RE_ALERT_DROP_PCT
        )
        if not ok:
            stats["cooldown"] += 1
            continue

        if note:
            deal = StealAlert(**{**deal.__dict__, "override_note": note})
        if notifier.send(deal):
            stats["alerts"] += 1
            if not notifier.dry_run or lock_on_dry_run:
                db.mark_sent(key, snap.observed_at, snap.price)

    return stats, best_by_category


def main() -> None:
    p = argparse.ArgumentParser(description="GitHub Actions 24/7 Protein Deal Sniper")
    p.add_argument("--catalog", type=Path, default=Path("catalog.csv"))
    p.add_argument("--db", type=Path, default=Path("data/protein_sniper.db"))
    p.add_argument("--backend-url", type=str, default="http://127.0.0.1:8000")
    p.add_argument("--scraper-data-dir", type=Path, default=Path("scraper/data"))
    p.add_argument("--pincode", type=str, default=os.environ.get("DELIVERY_PINCODE", ""))
    p.add_argument("--test-ping", action="store_true", help="Send a status summary ping to Telegram")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    rules = load_rules(args.catalog)
    notifier = TelegramSniper(
        token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
        dry_run=args.dry_run,
    )

    spec = wait_for_backend(args.backend_url)
    set_backend_location(args.backend_url, spec, args.pincode.strip())

    all_snaps: list[PriceSnapshot] = []
    for q in DEFAULT_QUERIES:
        snaps = query_backend_search(args.backend_url, spec, q, args.pincode.strip())
        print(f"[SCAN] Query '{q}' -> {len(snaps)} listings across target stores")
        all_snaps.extend(snaps)

    if not all_snaps:
        print("[INFO] Checking scraper SQLite fallback...")
        all_snaps = fallback_read_scraper_sqlite(args.scraper_data_dir)
        print(f"[SCAN] SQLite fallback -> {len(all_snaps)} listings")

    stores_seen = sorted({s.store for s in all_snaps})
    print(f"[INFO] Stores responding this run: {stores_seen or 'None'}")

    db = SniperDB(args.db)
    try:
        db.prune_old(keep_days=35)
        stats, best_by_cat = process_batch(all_snaps, rules, db, notifier)
        print(f"[DONE] Stats: {stats}")
        for label, (cpg, snap) in sorted(best_by_cat.items()):
            print(
                f"  Cheapest {label}: ₹{cpg:.2f}/g — {snap.product_name} "
                f"({snap.pack_text}) @ ₹{snap.price:.0f} on {snap.store}"
            )

        if args.test_ping:
            lines = [
                "✅ <b>Protein Sniper is LIVE on GitHub Actions!</b>",
                f"Stores responding: <b>{html.escape(', '.join(stores_seen) or 'None (check Actions log)')}</b>",
                f"Scanned: {stats['raw']} items | Matched: {stats['matched']} | Steal alerts: {stats['alerts']}",
            ]
            if best_by_cat:
                lines.append("\n<b>Cheapest seen right now:</b>")
                for label, (cpg, snap) in sorted(best_by_cat.items()):
                    lines.append(
                        f"• {html.escape(label)}: <b>₹{cpg:.2f}/g</b> "
                        f"({html.escape(snap.product_name)} @ ₹{snap.price:.0f} on {html.escape(snap.store)})"
                    )
            lines.append("\nFrom now on, you'll only get pinged on real 45%+ / ultra-low ₹/g steals.")
            notifier.send_raw_html("\n".join(lines))
    finally:
        db.close()


if __name__ == "__main__":
    main()
