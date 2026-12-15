"""retailpro_master.py - the Supply Chain master data, from Retail Pro.

Every SC app read "Supplier and Branch Info.xlsx" from SharePoint. From 15 Dec 2026 (Phoenix) they read Retail Pro, which
holds the same lists: each code's supplier, Local / International, Money Maker, Commercial and Bundle, and the branches.
The SC gateway serves it laid out like that Excel, so an app's own parser reads it unchanged. SharePoint is not used, and
the Excel is retired: a change is made in Retail Pro (product card -> Supply Chain planning, or Inventory -> Smart
ordering -> Master data) and is here at the app's next run.

    fetch(dest, base, user, key) -> {"ok", "status", "built", "changed"}

Never raises. When Retail Pro cannot be read, the copy at `dest` stays and the status says so. The same file is in every
app that reads the master; keep the copies alike. Standard library only (openpyxl is used to check the file when present).
"""
from __future__ import annotations

import base64
import io
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

ENDPOINT = "RetailProMasterWorkbook"
SOURCE = "Retail Pro (SC gateway)"
MIN_SKUS = 3000          # fewer is a broken export, not an edit


def _check(body: bytes) -> str | None:
    """None when the workbook is whole, else what is wrong with it."""
    if body[:2] != b"PK":
        return "not a workbook"
    try:
        import openpyxl
    except ImportError:
        return None
    wb = openpyxl.load_workbook(io.BytesIO(body), read_only=True, data_only=True)
    try:
        missing = [s for s in ("State", "Branch", "SKU Information") if s not in wb.sheetnames]
        if missing:
            return "missing sheet(s) " + ", ".join(missing)
        n = sum(1 for r in wb["SKU Information"].iter_rows(min_row=2, max_col=1, values_only=True) if r and r[0])
        return None if n >= MIN_SKUS else f"only {n} codes"
    finally:
        wb.close()


def fetch(dest, base: str, user: str, key: str, timeout: int = 180) -> dict:
    """Refresh `dest` from Retail Pro. The file's date becomes the time it was last known to match Retail Pro."""
    dest = Path(dest)
    note = dest.with_name(dest.name + ".source.json")
    kept = " (using the last copy)" if dest.exists() else ""

    def no(why):
        return {"ok": False, "status": f"Retail Pro master data unavailable: {why}{kept}", "built": None, "changed": False}

    if "cin7.com" in (base or "cin7.com"):
        return no("this machine does not go through the SC gateway")
    req = urllib.request.Request(f"{base.rstrip('/')}/{ENDPOINT}", headers={
        "Authorization": "Basic " + base64.b64encode(f"{user}:{key}".encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body, built, digest = r.read(), r.headers.get("X-Gateway-Built"), r.headers.get("X-Master-Hash")
        try:
            have = json.loads(note.read_text(encoding="utf-8")).get("hash")
        except (OSError, ValueError):
            have = None
        if dest.exists() and digest and have == digest:
            os.utime(dest)
            return {"ok": True, "status": f"up-to-date with Retail Pro ({built})", "built": built, "changed": False}
        wrong = _check(body)
        if wrong:
            return no(wrong)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(body)
        tmp.replace(dest)
        note.write_text(json.dumps({"source": SOURCE, "hash": digest, "built": built}), encoding="utf-8")
        return {"ok": True, "status": f"refreshed from Retail Pro ({built})", "built": built, "changed": True}
    except urllib.error.HTTPError as e:
        return no(f"HTTP {e.code}")
    except Exception as e:  # noqa: BLE001 - a master refresh must never take a run down, only show
        return no(str(e)[:120])
