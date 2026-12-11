"""Measured request categories and dated API-equivalent estimates for wire 1.5."""
from __future__ import annotations

from datetime import datetime
import json

CATEGORIES = ("inputOther", "output", "inputCacheRead", "inputCacheCreation")
# USD cents per million tokens. The standard coding alias uses a substitute tariff.
RATES = {"kimi-for-coding": (95, 400, 19, 95), "kimi-for-coding-highspeed": (190, 800, 38, 190),
         "k3": (300, 1500, 30, 300), "k3-256k": (300, 1500, 30, 300),
         "k3.1-pro": (200, 1000, 20, 200), "k3.1-pro-highspeed": (400, 2000, 20, 400)}
TARIFF_DATE = "2026-12-11"


def accumulate(periods, model, record):
    instant = record.get("time")
    try:
        day = datetime.fromtimestamp(instant / 1000).date().isoformat() if type(instant) in (float, int) else None
    except (OverflowError, OSError, ValueError):
        day = None
    key = model, day
    if key not in periods and len(periods) >= 8192:
        raise ValueError("Kimi journal exceeds the accounting period limit")
    row = periods.setdefault(key, {"model": model, "day": day, "requests": 0, "measured": {}, "missing": {}})
    row["requests"] += 1
    usage = record["usage"]
    placeholder = all(type(usage.get(k)) is int and usage[k] == 0 for k in CATEGORIES)
    for k in CATEGORIES:
        count = usage.get(k)
        if type(count) is int and 0 <= count <= 2**63 - 1 and not placeholder:
            row["measured"][k] = row["measured"].get(k, 0) + count
        else:
            row["missing"][k] = row["missing"].get(k, 0) + 1


def estimate(row):
    model = row["model"]
    alias = model.removeprefix("kimi-code/")
    rates = RATES.get(alias) if model.startswith("kimi-code/") else None
    amount = sum(rate * row["measured"].get(k, 0) for k, rate in zip(CATEGORIES, rates)) if rates and row["measured"] else None
    return {**row, "api_equivalent_usd": amount / 100_000_000 if amount is not None else None,
            "reported_charge": None, "estimate_basis": {
                "currency": "USD", "tariff_date": TARIFF_DATE, "rates_cents_per_million": dict(zip(CATEGORIES, rates)) if rates else None,
                "tariff": "K2.7 Code" if alias == "kimi-for-coding" else alias if rates else None,
                "substitute": alias == "kimi-for-coding", "write_ttl": "5 minutes" if rates and alias.startswith("k3") else None,
                "coverage": "unpriced" if not rates else "partial" if row["missing"] else "measured"}}


def matches_checkpoint(db, thread_id, native_id, expected):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kimi_accounting_periods'").fetchone():
        return not expected
    actual = dict(db.execute("SELECT agent_id,digest FROM kimi_accounting_periods WHERE thread_id=? AND native_id=?",
                             (thread_id, native_id)))
    return actual == {agent: row["digest"] for agent, row in expected.items()}


def checkpoints(store, thread_id, native_id):
    with store.reading(), store._connection() as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(kimi_accounting_periods)")}
        if not columns:
            return {}
        if "end_offset" not in columns:
            return {agent: {"digest": value, "start": None, "end": None, "periods": []}
                    for agent, value in db.execute("SELECT agent_id,digest FROM kimi_accounting_periods WHERE thread_id=? AND native_id=?",
                                                   (thread_id, native_id))}
        return {agent: {"digest": digest, "start": start, "end": end, "periods": json.loads(data)}
                for agent, digest, start, end, data in db.execute("""SELECT agent_id,digest,start_offset,end_offset,periods_json
                FROM kimi_accounting_periods WHERE thread_id=? AND native_id=?""", (thread_id, native_id))}


def price_increment(row, prior):
    if not prior:
        return estimate(row)
    if row["requests"] == prior["requests"] and row["measured"] == prior["measured"] and row["missing"] == prior["missing"]:
        return prior
    delta = {**row, "requests": row["requests"] - prior["requests"]}
    for key in ("measured", "missing"):
        delta[key] = {k: v - prior[key].get(k, 0) for k, v in row[key].items() if (v != prior[key].get(k, 0) or key == "measured")}
    increment = estimate(delta)
    lots = list(prior.get("tariff_periods", [{k: prior[k] for k in ("requests", "measured", "missing",
                                                                    "estimate_basis", "api_equivalent_usd")}]))
    lot = {k: increment[k] for k in ("requests", "measured", "missing", "estimate_basis", "api_equivalent_usd")}
    if lots[-1]["estimate_basis"] == lot["estimate_basis"]:
        last = lots[-1].copy()
        last["requests"] += lot["requests"]
        for key in ("measured", "missing"):
            last[key] = {k: last[key].get(k, 0) + lot[key].get(k, 0) for k in last[key].keys() | lot[key].keys()}
        amounts = [n for n in (last["api_equivalent_usd"], lot["api_equivalent_usd"]) if n is not None]
        last["api_equivalent_usd"] = sum(amounts) if amounts else None
        lots[-1] = last
    else:
        lots.append(lot)
    amounts = [v["api_equivalent_usd"] for v in lots if v["api_equivalent_usd"] is not None]
    return {**estimate(row), "api_equivalent_usd": sum(amounts) if amounts else None, "tariff_periods": lots}


def prepare(journals, previous):
    rows = []
    for journal in journals:
        provenance = journal["provenance"]
        agent, digest = provenance["agent_id"], provenance["prefix_sha256"]
        checkpoint = previous.get(agent, {})
        if checkpoint.get("digest") == digest:
            continue
        periods = {(r["model"], r["day"]): r for r in checkpoint.get("periods", [])} if journal["extends_previous"] else {}
        priced = [price_increment(r, periods.get((r["model"], r["day"]))) for r in journal["periods"]]
        rows.append((agent, digest, json.dumps(priced, separators=(",", ":")), provenance["start_offset"], provenance["end_offset"]))
    return rows


def persist(db, thread_id, native_id, rows):
    if not rows:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS kimi_accounting_periods (
        thread_id TEXT NOT NULL, native_id TEXT NOT NULL, agent_id TEXT NOT NULL, digest TEXT NOT NULL,
        periods_json TEXT NOT NULL, start_offset INTEGER, end_offset INTEGER, PRIMARY KEY(thread_id,native_id,agent_id))""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(kimi_accounting_periods)")}
    if "start_offset" not in columns:
        db.execute("ALTER TABLE kimi_accounting_periods ADD COLUMN start_offset INTEGER")
        db.execute("ALTER TABLE kimi_accounting_periods ADD COLUMN end_offset INTEGER")
    db.executemany("""INSERT INTO kimi_accounting_periods VALUES (?,?,?,?,?,?,?) ON CONFLICT(thread_id,native_id,agent_id)
        DO UPDATE SET digest=excluded.digest, periods_json=excluded.periods_json,
        start_offset=excluded.start_offset, end_offset=excluded.end_offset""",
        [(thread_id, native_id, *row) for row in rows])


def read(db, thread_id, scope):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kimi_accounting_periods'").fetchone():
        return []
    periods = []
    for native, agent, data in db.execute("""SELECT native_id,agent_id,periods_json FROM kimi_accounting_periods
            WHERE thread_id=? AND (?='including_native_children' OR agent_id='main') ORDER BY native_id,agent_id""",
            (thread_id, scope)):
        periods.extend({**row, "native_id": native, "agent_id": agent, "scope": scope} for row in json.loads(data))
    return periods
