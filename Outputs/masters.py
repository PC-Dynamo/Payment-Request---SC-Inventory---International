#!/usr/bin/env python3
"""
masters.py - the Supplier and Branch Info master, read into lookup tables.

Source of truth: RETAIL PRO, through the SC gateway, since 15 Dec 2026 (retailpro_master.py), laid out as the retired
"Supplier and Branch Info.xlsx" was:
    - sheet "Branch"          branch/delivery name -> State
    - sheet "State"           long state name -> 5 state codes (WA/NSW/VIC/SA/QLD)
    - sheet "SKU Information" SKU -> Supplier, Local/International, Commercial/not

No Excel and no SharePoint. A supplier, type or Commercial flag is changed on the Retail Pro product card (Supply Chain
planning) and is here at the next run. The cache keeps the last copy for a run that cannot reach Retail Pro, and the
report always states the date it was last known to match, so a frozen master shows.
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import openpyxl

import cin7_client
import retailpro_master

HERE = Path(__file__).resolve().parent
CACHE_DIR = HERE / "cache"
MASTER_CACHE = CACHE_DIR / "master_supplier_branch.xlsx"

STATE_CODES = ["NSW", "VIC", "QLD", "WA", "SA"]
STALE_AFTER_DAYS = 7


# ------------------------------------------------------------------ retrieval
def sync_master(force: bool = False) -> dict:
    """Refresh the cached master from Retail Pro and report where it came from and how old it is. Never raises: a failed
    refresh must be visible in the report, not fatal to the run. (`force` is kept for the callers; every call asks.)"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    status = retailpro_master.fetch(MASTER_CACHE, cin7_client.BASE_URL, cin7_client.USERNAME, cin7_client.PASSWORD)["status"]
    if not MASTER_CACHE.exists():
        return {"status": f"MISSING ({status})", "file_date": None, "age_days": None,
                "stale": True}
    mtime = dt.datetime.fromtimestamp(MASTER_CACHE.stat().st_mtime, tz=dt.timezone.utc)
    age = (dt.datetime.now(dt.timezone.utc) - mtime).days
    return {"status": status, "file_date": mtime.date().isoformat(),
            "age_days": age, "stale": age > STALE_AFTER_DAYS}


# -------------------------------------------------------------------- parsing
def _norm(v) -> str:
    """Cin7 and the master both carry non-breaking spaces, tabs and padding."""
    if v is None:
        return ""
    return re.sub(r"\s+", " ", str(v).replace("\xa0", " ")).strip()


def _key(v) -> str:
    return _norm(v).lower().rstrip(" ,")


def load_masters(path: Path | None = None) -> dict:
    src = path or MASTER_CACHE
    wb = openpyxl.load_workbook(src, data_only=True, read_only=True)

    state_map: dict[str, str] = {}
    if "State" in wb.sheetnames:
        for row in wb["State"].iter_rows(min_row=2, values_only=True):
            if not row or not row[0] or _key(row[0]) == "state":
                continue
            state_map[_key(row[0])] = _norm(row[1]).upper()
    for code in STATE_CODES:
        state_map.setdefault(code.lower(), code)

    branch_state: dict[str, str] = {}
    branch_name: dict[str, str] = {}
    if "Branch" in wb.sheetnames:
        for row in wb["Branch"].iter_rows(min_row=2, values_only=True):
            if not row or not row[0] or _key(row[0]) == "branch":
                continue
            raw, aging, state, dynamics = (list(row) + [None] * 4)[:4]
            code = _norm(state).upper()
            if code not in STATE_CODES:
                code = state_map.get(_key(state), "")
            tidy = _norm(aging) or _norm(raw)
            for spelling in (raw, aging, dynamics):
                k = _key(spelling)
                if k:
                    branch_state.setdefault(k, code)
                    branch_name.setdefault(k, tidy)

    sku: dict[str, dict] = {}
    supplier_type: dict[str, str] = {}
    if "SKU Information" in wb.sheetnames:
        it = wb["SKU Information"].iter_rows(values_only=True)
        header = [_norm(h).lower() for h in next(it)]

        def col(*names, default=None):
            for n in names:
                for i, h in enumerate(header):
                    if h.startswith(n):
                        return i
            return default

        i_code = col("sku code", "code", default=0)
        i_sup = col("supplier name", default=2)
        i_type = col("type", default=3)
        i_comm = col("commercial/")
        for row in it:
            if not row or not row[i_code]:
                continue
            code = _norm(row[i_code]).upper()
            sup = _norm(row[i_sup]) if i_sup is not None else ""
            typ = _norm(row[i_type]).title() if i_type is not None else ""
            comm = _key(row[i_comm]) if i_comm is not None else ""
            sku[code] = {
                "supplier": sup,
                "type": typ,                                   # Local / International
                # "not commercial" -> Retail; anything else non-blank -> Commercial
                "segment": "Retail" if (not comm or comm.startswith("not")) else "Commercial",
            }
            if sup and typ:
                supplier_type.setdefault(_key(sup), typ)
    wb.close()
    return {
        "state_map": state_map,
        "branch_state": branch_state,
        "branch_name": branch_name,
        "sku": sku,
        "supplier_type": supplier_type,
        "counts": {"branches": len(branch_state), "skus": len(sku),
                   "suppliers": len(supplier_type)},
    }


# ------------------------------------------------------------------- resolvers
# Cin7 spells the same branch several ways ("Brendale Branch + QLD DC" vs
# "Brendale Branch + QLD DC , QLD"). Require a real overlap and take the
# LONGEST candidate so a short key such as "Commercial" cannot swallow others.
_MIN_PREFIX = 8


def _best_prefix(table: dict[str, str], k: str):
    best = None
    for cand in table:
        if len(cand) < _MIN_PREFIX or len(k) < _MIN_PREFIX:
            continue
        if (k.startswith(cand) or cand.startswith(k)) and (best is None or len(cand) > len(best)):
            best = cand
    return table[best] if best else None


def resolve_state(m: dict, delivery_company: str, delivery_state: str) -> str:
    """The branch master wins; Cin7's own deliveryState is the fallback."""
    k = _key(delivery_company)
    if m["branch_state"].get(k):
        return m["branch_state"][k]
    hit = _best_prefix(m["branch_state"], k)
    if hit:
        return hit
    ks = _key(delivery_state)
    if m["state_map"].get(ks):
        return m["state_map"][ks]
    up = _norm(delivery_state).upper()
    return up if up in STATE_CODES else ""


def resolve_branch(m: dict, delivery_company: str) -> str:
    k = _key(delivery_company)
    return m["branch_name"].get(k) or _best_prefix(m["branch_name"], k) or _norm(delivery_company)


def supplier_type(m: dict, supplier: str) -> str:
    """Local / International for a Cin7 supplier name, '' when unknown."""
    k = _key(supplier)
    if k in m["supplier_type"]:
        return m["supplier_type"][k]
    return _best_prefix(m["supplier_type"], k) or ""
