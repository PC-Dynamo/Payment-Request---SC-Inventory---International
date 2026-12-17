#!/usr/bin/env python3
"""
selftest.py - checks the rules and the built data. Exit 1 on any failure.

  python selftest.py          # rules + checks on the current cache/payload
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger as L  # noqa: E402
import payments as P  # noqa: E402
import terms as T  # noqa: E402

FAILS: list[str] = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)
        print("  FAIL", msg)


def D(s):
    return dt.date.fromisoformat(s)


def test_request_days():
    # USD runs Tuesday, AUD runs Thursday. 2026-09-25 Fri, 09-29 Tue, 10-01 Thu.
    tue, thu = (1,), (3,)
    check(P.next_request_day(D("2026-09-29"), tue) == D("2026-09-29"), "Tuesday is a USD pay run")
    check(P.next_request_day(D("2026-09-25"), tue) == D("2026-09-29"), "Friday -> next Tuesday")
    check(P.next_request_day(D("2026-09-29"), thu) == D("2026-10-01"), "AUD charges -> Thursday")
    check(P.request_day_for(D("2026-10-08"), D("2026-09-25"), tue) == D("2026-10-06"),
          "due Thu 8 Oct -> Tuesday 6 Oct run")
    check(P.request_day_for(D("2026-10-13"), D("2026-09-25"), tue) == D("2026-10-13"),
          "due on a Tuesday -> that Tuesday")
    check(P.request_day_for(D("2026-01-01"), D("2026-09-25"), tue) == D("2026-09-29"),
          "overdue -> next pay run, never dropped")
    check(P.weekdays_for("AUD") == (3,) and P.weekdays_for("USD") == (1,) and P.weekdays_for("GBP") == (1,),
          "pay-run day follows the currency")


def test_po_list():
    check(P.po_list("PO 128830 - Impulse \nPO-127734 / PO128830") == ["PO-128830", "PO-127734"],
          "po_list parses and de-duplicates mixed PO spellings")
    check(P.po_list("PI-2026-1") == [], "po_list ignores short numbers")


def test_terms():
    cases = [
        ("Full payment - should be made at least one week before the shipment arrives", None, 0, "eta", -7),
        ("20% Deposit, 80% against copy of shipping docs", "20", 20, "etd", 7),
        ("45 days from the sailing day", None, 0, "etd", 45),
        ("100% payment within 14 days of container receipt", "100", 0, "eta", 14),
        ("30% deposit,  Balance payment when products arrieved Lisbon, Portugal port.", "30", 30, "eta", 0),
        ("100% advance payment", "100", 0, "order", 0),
        ("30% T/T before mass production,70% at sight at B/L", None, 30, "etd", 7),
        ("40% Deposit, 60% to be paid before booking the shipping space", "40", 40, "etd", -7),
        ("30% Deposit, 70% final payment - Paid 7 days after shipment", "30", 30, "etd", 7),
    ]
    for text, dep, want_dep, anchor, off in cases:
        r = T.parse_terms({"terms": text, "deposit_pct": dep,
                           "due_days": 45 if "sailing" in text else (14 if "14 days" in text else
                                                                     (7 if "7 days after" in text else None)),
                           "basis": ""})
        check((r["deposit_pct"], r["balance_anchor"], r["balance_offset"]) == (want_dep, anchor, off),
              f"terms {text[:40]!r} -> {r['deposit_pct'], r['balance_anchor'], r['balance_offset']}")
    check(T.parse_terms(None)["source"] == "default", "missing terms fall back to a default")

    book = T.TermsBook([{"supplier_name": "Nantong Kylin"}, {"supplier_name": "Qingdao CSP Industry and Trade Co.,ltd"},
                        {"supplier_name": "Shandong VOG Sports Products Co Ltd"}, {"supplier_name": "FDF"}])
    check(book.match("NANTONG RUIMING SUPPLY CHAIN CO.,LTD.") is None, "a shared city name is not a match")
    check(book.match("SHANDONG CROSSMAX FITNESS CO.,LTD") is None, "Crossmax is not VOG")
    check((book.match("FDF Limited") or {}).get("supplier_name") == "FDF", "FDF Limited -> FDF")
    check((book.match("Qingdao CSP Industry and Trade Co.,ltd") or {}).get("supplier_name")
          == "Qingdao CSP Industry and Trade Co.,ltd", "exact name matches")


def test_merge():
    base = {"source": "auto", "po": "PO-10001", "po_list": ["PO-10001"], "vendor": "X", "state": "WA",
            "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None}
    auto = [
        {**base, "line_id": "PO-10001|deposit", "kind": "deposit", "amount_auto": 30.0, "due_auto": "2026-09-01"},
        {**base, "line_id": "PO-10001|balance", "kind": "balance", "amount_auto": 70.0, "due_auto": "2026-11-20"},
        {**base, "line_id": "PO-2|full", "po": "PO-2", "kind": "full", "amount_auto": 5.0, "due_auto": None},
        {**base, "line_id": "PO-3|deposit", "po": "PO-3", "kind": "deposit", "amount_auto": 9.0,
         "due_auto": "2026-01-01", "assumed_paid": "deposit assumed paid"},
    ]
    states = {"PO-10001|balance": {"amount": 71.5, "status": None}}
    manual = [{"id": 1, "po_refs": "PO 10001", "pay_type": "GST Payment", "currency": "AUD", "amount": 10.0,
               "due_date": None, "status": None}]
    rows, when = P.merge(auto, states, manual, D("2026-09-25"), 4)
    by = {r["line_id"]: r for r in rows}
    check(by["PO-10001|deposit"]["status"] == "For Payment" and by["PO-10001|deposit"]["overdue"],
          "overdue deposit is For Payment and flagged")
    check(by["PO-10001|deposit"]["request_date"] == "2026-09-29", "overdue line joins the next Tuesday run")
    check(by["PO-10001|balance"]["status"] == "Forecast" and by["PO-10001|balance"]["amount"] == 71.5,
          "future balance is Forecast and keeps the amount override")
    check(not by["PO-10001|balance"]["in_window"], "20 Nov is outside the 4-week window")
    check(by["PO-2|full"]["status"] == "Date TBC", "no ETA -> Date TBC")
    check(by["PO-3|deposit"]["status"] == "Paid" and by["PO-3|deposit"]["status_assumed"],
          "assumed-paid deposit")
    check(by["M1"]["status"] == "For Payment" and by["M1"]["state"] == "WA",
          "manual line with no due date goes in this request and inherits the PO state")
    check(by["M1"]["this_request"], "manual line is in this request batch")


def test_ledger():
    with tempfile.TemporaryDirectory() as tmp:
        L.DB = Path(tmp) / "t.db"
        L.set_line_state("PO-1|full", {"status": "Paid", "paid_date": "2026-09-25"}, "t")
        check(L.all_line_states()["PO-1|full"]["status"] == "Paid", "line state stored")
        L.set_line_state("PO-1|full", {"status": ""}, "t")
        check(L.all_line_states()["PO-1|full"]["status"] is None, "blank clears an override")
        for bad in ({"paid_date": "31/12/2026"}, {"status": "Maybe"}, {"amount": "abc"}):
            try:
                L.set_line_state("PO-1|full", bad, "t")
                check(False, f"invalid value accepted: {bad}")
            except ValueError:
                pass
        mid = L.add_manual({"pay_type": "Freight Payment", "amount": "1,200"}, "t")
        m = L.all_manual()[0]
        check(m["currency"] == "USD" and m["amount"] == 1200.0, "freight defaults to USD, amount parsed")
        check(L.add_manual({"pay_type": "Cartage", "amount": 1}, "t", seed_key="k") is not None and
              L.add_manual({"pay_type": "Cartage", "amount": 1}, "t", seed_key="k") is None,
              "seed key imports a line once")
        L.delete_manual(mid, "t")
        check(all(x["id"] != mid for x in L.all_manual()), "deleted line hidden")
        check(len(L.recent_audit()) >= 5, "every change is audited")
    L.DB = HERE / "ledger.db"


def test_data():
    cache_p, payload_p = HERE / "payment_cache.json", HERE / "report_payload.json"
    if not cache_p.exists() or not payload_p.exists():
        print("  (no cache/payload yet - data checks skipped)")
        return
    cache = json.loads(cache_p.read_text(encoding="utf-8"))
    payload = json.loads(payload_p.read_text(encoding="utf-8"))
    auto = payload["auto_lines"]
    bulk_listed = {ln["po"] for ln in auto if ln.get("bulk")}
    open_pos = {r for r, p in cache["pos"].items()
                if p["is_open"] and p["stage_raw"] not in P.BULK_STAGES} | bulk_listed
    listed = {ln["po"] for ln in auto}
    check(open_pos == listed, f"every open PO has payment lines ({len(open_pos ^ listed)} differ)")
    by_po: dict[str, float] = {}
    for ln in auto:
        by_po[ln["po"]] = by_po.get(ln["po"], 0) + ln["pct"]
        check(ln["amount_auto"] >= 0, f"{ln['line_id']} negative amount")
        check(ln["state"] in ("NSW", "VIC", "QLD", "WA", "SA", ""), f"{ln['line_id']} bad state {ln['state']}")
        check(ln["segment"] in ("Retail", "Commercial"), f"{ln['line_id']} bad segment")
    check(all(abs(v - 100) < 1e-6 for po, v in by_po.items() if po not in bulk_listed),
          "each PO's milestones add to 100% (a bulk order carries only its deposit)")
    check(len({ln["line_id"] for ln in auto}) == len(auto), "line ids are unique")
    no_state = [ln["po"] for ln in auto if not ln["state"] and not ln.get("bulk")]
    check(not no_state, f"POs with no state: {no_state[:5]}")
    wm = cache["meta"].get("po_watermark")
    check(bool(wm), "incremental watermark is set")
    rows, _ = P.merge(auto, {}, [], dt.date.today(), 4, payload.get("po_index"), payload.get("branch_state"))
    check(all(r["request_date"] is None or dt.date.fromisoformat(r["request_date"]).weekday() in (1, 3)
              for r in rows), "every pay-run date is a Tuesday or Thursday")


def test_uat_rules():
    """Rules added after the 6 Oct 2026 UAT."""
    import update_cache as U
    check(U._iso("2026-10-24T17:30:00Z") == "2026-10-25", "Cin7 UTC timestamp -> Perth date")
    check(U._iso("2026-10-24T03:00:00Z") == "2026-10-24", "morning UTC stays the same Perth day")
    rule = T.parse_terms({"terms": "20% Deposit, 80% against copy of shipping docs", "deposit_pct": "20"})
    cal = {"deposit_rate": 0.33, "deposit_pos": 36, "anchor": "eta", "offset_days": -9, "n": 51}
    r2 = P._calibrated(rule, cal)
    check(r2["deposit_pct"] == 0 and r2["balance_anchor"] == "eta" and r2["balance_offset"] == -9,
          "rarely-used deposit dropped, timing from history")
    check(P._calibrated(rule, {"deposit_rate": 0.9, "deposit_pos": 10})["deposit_pct"] == 20,
          "a deposit the team still uses is kept")
    po = {"is_open": True, "stage_raw": "New", "is_approved": False, "supplier": "X", "po_date": "2026-10-01",
          "eta_cin7": "2026-12-01", "value_usd": 100.0, "usd_exact": True, "ship": {}, "state": "WA"}
    lines, st = P.auto_lines({"pos": {"PO-50001": po}}, [], {}, {}, {})
    rows, _ = P.merge(lines, {}, [], D("2026-10-05"), 4)
    check(all(r["status"] == "Awaiting Approval" and not r["in_window"] for r in rows),
          "unapproved New PO is listed but never requested")
    po2 = dict(po, stage_raw="On Its Way", is_approved=True)
    lines, _ = P.auto_lines({"pos": {"PO-50002": po2}}, [], {}, {}, {})
    rows, _ = P.merge(lines, {"PO-50002|balance": {"status": "Requested", "request_date": "2026-10-06",
                                                    "amount": 99.0}}, [], D("2026-10-05"), 4)
    full = [r for r in rows if r["kind"] == "full"][0]
    check(full["status"] == "Requested" and full["amount"] == 99.0,
          "a record on the old balance line carries over to the single full payment")


def test_uat_13oct():
    """Rules added after the 13 Oct 2026 UAT (Idelyn)."""
    base = {"source": "auto", "po": "PO-60001", "po_list": ["PO-60001"], "vendor": "X", "state": "WA",
            "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None, "kind": "full",
            "line_id": "PO-60001|full", "amount_auto": 10.0, "due_auto": "2026-10-08"}
    rows, when = P.merge([base], {"PO-60001|full": {"request_date": "2026-10-06", "amount": 9.0}},
                         [], D("2026-10-14"), 4)
    r = rows[0]
    check(r["request_date"] == "2026-10-20" and r["carried_from"] == "2026-10-06" and r["status"] == "For Payment",
          "unpaid line planned for a past pay run moves to the next one")
    check(when["next_request"] == "2026-10-20" and when["next_request_aud"] == "2026-10-15",
          "next runs: Tuesday USD, Thursday AUD")
    rows, _ = P.merge([base], {"PO-60001|full": {"status": "Requested", "request_date": "2026-10-06"}},
                      [], D("2026-10-14"), 4)
    check(rows[0]["request_date"] == "2026-10-06", "a line already sent to Accounts keeps its date")
    man = [{"id": 7, "po_refs": "", "pay_type": "GST Payment", "currency": "AUD", "amount": 5.0,
            "due_date": None, "status": None}]
    rows, _ = P.merge([], {}, man, D("2026-10-14"), 4)
    check(rows[0]["request_date"] == "2026-10-15", "AUD charge with no due date -> Thursday run")
    check(not P._evidence({"finalised": 1}) and P._evidence({"status": "Paid"}),
          "a ticked Final box alone is not evidence of a deposit")
    rule = T.parse_terms(None)
    r2 = P._calibrated(rule, {"deposit_rate": 1.0, "deposit_pos": 5, "deposit_pct": 30})
    check(r2["deposit_pct"] == 30, "a deposit the supplier always takes is added from history")
    po = {"is_open": True, "stage_raw": "On Its Way", "is_approved": True, "supplier": "X",
          "po_date": "2026-08-01", "eta_cin7": "2026-10-31", "value_usd": 100.0, "usd_exact": True,
          "state": "WA", "ship": {"eta": "2026-10-24", "eta_shipper": "2026-10-17", "etd": "2026-09-10"}}
    lines, _ = P.auto_lines({"pos": {"PO-60002": po}}, [], {}, {}, {})
    check(lines[0]["eta_port"] == "2026-10-24",
          "forwarder ETA follows a Cin7 ETA change made before the Shipment Schedule re-reads it")
    po["eta_cin7"] = "2026-10-25"
    lines, _ = P.auto_lines({"pos": {"PO-60002": po}}, [], {}, {}, {})
    check(lines[0]["eta_port"] == "2026-10-17", "a one-day rounding difference is ignored")


def test_oct15():
    """ACC remarks, payment archive, OneDrive backup layout (15 Oct 2026)."""
    import build_report as BR
    with tempfile.TemporaryDirectory() as tmp:
        L.DB = Path(tmp) / "t.db"
        rm = L.get_remarks()
        check("CSP - 14 days - prior to arrival" in rm["acc"]["text"] and "FDF - 45 days" in rm["acc"]["text"],
              "ACC block starts with the two points from the workbook")
        check(rm["sc"]["text"].startswith("K-Life"), "SC block starts with the known SC arrangements")
        saved = L.set_remark("acc", "Line one\r\nLine two", "acc@test")
        check(saved["text"] == "Line one\nLine two" and saved["updated_by"] == "acc@test", "remarks save with author")
        for bad in (("xx", "t"), ("sc", "x" * (L.REMARK_MAX + 1))):
            try:
                L.set_remark(*bad, "t")
                check(False, f"bad remark accepted: {bad[0]}")
            except ValueError:
                pass
        ln = {"line_id": "PO-70001|full", "po": "PO-70001", "kind": "full", "supplier": "X", "vendor": "X",
              "currency": "USD", "amount_auto": 10.0, "due_auto": "2026-10-01", "flags": [], "stage": "On Its Way"}
        check(BR.is_payment_record({"status": "Paid"}) and not BR.is_payment_record({"finalised": 1})
              and not BR.is_payment_record({"amount": 5.0}), "only paid / requested / written-off lines are archived")
        check(BR.effective_state(ln, {"PO-70001|balance": {"status": "Paid"}}) == {"status": "Paid"},
              "a full line reads its old balance record")
        L.archive_lines([ln])
        snaps = L.archived_snapshots()
        closed = BR.closed_archive(snaps, [], {"pos": {"PO-70001": {"stage": "Received"}}})
        check(len(closed) == 1 and closed[0]["archived"] and closed[0]["stage"] == "Received",
              "a recorded line outlives its PO once Cin7 closes it")
        check(BR.closed_archive(snaps, [dict(ln)], {}) == [], "while the PO is open the live line is used")
        rows, _ = P.merge(closed, {"PO-70001|full": {"status": "Paid", "paid_date": "2026-10-13"}}, [],
                          D("2026-10-15"), 4)
        check(rows[0]["status"] == "Paid" and rows[0]["paid_date"] == "2026-10-13", "archived line keeps its record")
        rows[0]["not_final"] = False
        path = BR.write_register_xlsx(rows, {"_remarks": L.get_remarks(), "_terms_table": []},
                                      Path(tmp) / "reg.xlsx")
        import openpyxl
        wb = openpyxl.load_workbook(path)
        hdr = [c.value for c in wb["updated"][1]]
        check(wb.sheetnames[:2] == ["updated", "App register"] and hdr[11] == "Payment Status/Type"
              and hdr[8] == "ETA\n(Forwarder)" and hdr[23] == "%" and len(hdr) == 26
              and hdr[24:] == ["Paid Currency", "Paid Amount (AUD)"],
              "backup uses the team's register layout, Accounts' two columns after it")
        check(wb["updated"]["L2"].value == "Paid" and "Special Arrangements" in wb.sheetnames,
              "status wording and remarks sheet in the backup")
        wb.close()
    L.DB = HERE / "ledger.db"
    check(BR.status_type({"source": "auto", "kind": "deposit", "pct": 30, "status": "Paid"}) == "30% deposit paid"
          and BR.status_type({"source": "auto", "kind": "balance", "status": "For Payment"}) == "Balance for payment"
          and BR.status_type({"source": "manual", "pay_type": "GST Payment", "status": "Requested"}) == "GST Payment",
          "Payment Status/Type follows the team's wording")


def test_uat_16oct():
    """Rules added after the 16 Oct 2026 UAT (Idelyn): slipped plans, draft POs paid
    in advance, a deposit typed on a full payment."""
    import seed_from_reference as SR
    base = {"source": "auto", "po": "PO-80001", "po_list": ["PO-80001"], "vendor": "X", "state": "VIC",
            "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None, "kind": "full",
            "line_id": "PO-80001|full", "amount_auto": 10.0, "due_auto": "2026-11-17"}
    plan = {"request_date": "2026-10-20", "plan_due": "2026-10-20"}
    rows, _ = P.merge([base], {"PO-80001|full": plan}, [], D("2026-10-17"), 4)
    r = rows[0]
    check(r["request_date"] == "2026-11-17" and r["replanned_from"] == "2026-10-20" and r["status"] == "Forecast",
          "a planned date moves with the PO when its due date slips four weeks")
    check(any("moved +28 days" in f for f in r["flags"]) and base["flags"] == [],
          "the move is explained on the line (and the payload line is not touched)")
    rows, _ = P.merge([dict(base, due_auto="2026-10-25")], {"PO-80001|full": plan}, [], D("2026-10-17"), 4)
    check(rows[0]["request_date"] == "2026-10-20" and not rows[0].get("replanned_from"),
          "a move of a week or less keeps the plan")
    rows, _ = P.merge([base], {"PO-80001|full": dict(plan, plan_due=None)}, [], D("2026-10-17"), 4)
    check(rows[0]["request_date"] == "2026-10-20", "a plan earlier than the due date on purpose stays")
    rows, _ = P.merge([base], {"PO-80001|full": dict(plan, status="Requested")}, [], D("2026-10-17"), 4)
    check(rows[0]["request_date"] == "2026-10-20", "a line already sent to Accounts keeps its date")
    rows, _ = P.merge([base], {"PO-80001|full": dict(plan, paid_date="2026-10-20")}, [], D("2026-10-21"), 4)
    check(rows[0]["request_date"] == "2026-10-20" and rows[0]["status"] == "Paid"
          and not rows[0].get("replanned_from"),
          "a line Accounts paid by typing only the paid date keeps its run (PO-137130, 12 Nov)")
    cm = dict(base, line_id="PO-134847|balance", kind="balance", due_auto="2026-11-01")
    rows, _ = P.merge([cm], {"PO-134847|balance": {"request_date": "2026-11-03", "plan_due": "2026-10-20"}},
                      [], D("2026-10-28"), 4)
    check(rows[0]["request_date"] == "2026-11-03" and not rows[0].get("replanned_from"),
          "a plan already after the old due date is not pushed past the new one (Crossmax, 28 Oct)")
    early = {"request_date": "2026-11-03", "plan_due": "2026-11-10"}
    rows, _ = P.merge([dict(base, due_auto="2026-11-01")], {"PO-80001|full": early}, [], D("2026-10-26"), 4)
    check(rows[0]["request_date"] == "2026-11-03" and any("earlier" in f for f in rows[0]["flags"]),
          "a PO that comes forward keeps its planned date and is flagged (Accounts may have scheduled it)")
    dep = dict(base, line_id="PO-80001|deposit", kind="deposit", due_anchor="order", due_auto="2026-10-23")
    rows, _ = P.merge([dep], {"PO-80001|deposit": {"request_date": "2026-10-20", "plan_due": "2026-10-06"}},
                      [], D("2026-10-17"), 4)
    check(rows[0]["request_date"] == "2026-10-20" and not rows[0].get("replanned_from"),
          "a deposit keeps its plan when approval moves the PO date (VOG PO-140079)")

    gc = {"Qingdao Great Century Plastic Co.,Ltd": {"deposit_pct": 0, "anchor": "order", "offset_days": 0,
                                                    "rule": "100% T/T in advance"}}
    terms = [{"supplier_name": "Qingdao Great Century Plastic Co.,Ltd", "terms": "50% Deposit, 50% balance "
              "based on copy of B/L", "deposit_pct": "50", "basis": "B/L copy"}]
    po = {"is_open": True, "stage_raw": "NEW", "is_approved": False, "po_date": "2026-10-10",
          "supplier": "Qingdao Great Century Plastic Co.,Ltd ", "value_usd": 804.0, "usd_exact": True,
          "ship": {}, "state": "NSW"}
    lines, _ = P.auto_lines({"pos": {"PO-141290": po}}, terms, {"special_arrangements": gc}, {}, {})
    check(len(lines) == 1 and lines[0]["kind"] == "full" and lines[0]["due_auto"] == "2026-10-10",
          "Great Century: one payment, due on the PO date (paid in advance)")
    rows, _ = P.merge(lines, {}, [], D("2026-10-17"), 4)
    check(rows[0]["status"] == "Awaiting Approval", "a draft PO with nothing scheduled stays Awaiting Approval")
    rows, _ = P.merge(lines, {"PO-141290|full": {"request_date": "2026-10-20", "amount": 804.0}}, [],
                      D("2026-10-17"), 4)
    check(rows[0]["status"] == "For Payment" and rows[0]["this_request"]
          and any("draft PO" in f for f in rows[0]["flags"]),
          "a request date set on a draft PO puts it in the pay run, flagged")
    rows, _ = P.merge(lines, {"PO-141290|full": {"amount": 3102.4}}, [], D("2026-10-17"), 4)
    check(rows[0]["status"] == "Awaiting Approval", "an amount alone does not schedule a draft PO")
    rule = T.parse_terms({"terms": "100% T/T in advance", "basis": "Prepaid"})
    check(P._calibrated(rule, {"anchor": "etd", "offset_days": -28, "n": 12})["balance_anchor"] == "order",
          "payment history does not move an in-advance term")

    check(P.deposit_pct_of("Deposit 30%") == 30 and P.deposit_pct_of("Deposit") == 0
          and P.deposit_pct_of("Full payment 100%") is None, "deposit percentage read from a payment type")
    hl = {"is_open": True, "stage_raw": "Production-Allocated", "is_approved": True, "po_date": "2026-10-15",
          "supplier": "HEALTHLAND SAUNA EQUIPMENT CO.,LTD", "value_usd": 13312.0, "usd_exact": True,
          "eta_cin7": "2027-01-20", "ship": {}, "state": "VIC"}
    st = {"PO-142054|deposit": {"pay_type": "Deposit 30%", "amount": 4243.0, "request_date": "2026-10-20",
                                "invoice_no": "HL261015-L-2"}}
    lines, _ = P.auto_lines({"pos": {"PO-142054": hl}}, [], {}, {}, st)
    by = {ln["kind"]: ln for ln in lines}
    check(set(by) == {"deposit", "balance"} and by["deposit"]["pct"] == 30 and by["deposit"]["due_auto"] == "2026-10-21",
          "a deposit typed on a full payment splits the PO; the deposit falls due after approval")
    rows, _ = P.merge(lines, st, [], D("2026-10-17"), 4)
    rb = {r["kind"]: r for r in rows}
    check(rb["deposit"]["amount"] == 4243.0 and rb["deposit"]["this_request"]
          and rb["balance"]["amount"] == 9069.0 and rb["balance"]["status"] == "Forecast",
          "the balance is the PO value less the deposit, and is not lost")
    lines, _ = P.auto_lines({"pos": {"PO-142054": hl}}, [], {}, {}, {"PO-142054|deposit": {"pay_type": "Deposit 30%"}})
    check({ln["kind"] for ln in lines} == {"deposit", "balance"}, "the deposit type alone is enough to split")

    with tempfile.TemporaryDirectory() as tmp:
        L.DB = Path(tmp) / "t.db"
        L.set_line_state("PO-142054|full", {"pay_type": "Deposit 30%", "amount": 4243}, "rizqi@test")
        check(L.split_full_line("PO-142054", "rizqi@test") and "PO-142054|full" not in L.all_line_states()
              and L.all_line_states()["PO-142054|deposit"]["amount"] == 4243.0,
              "the full line's record moves to the deposit line")
        check(not L.split_full_line("PO-142054", "t"), "a PO split once is not split again")
        with L.connect() as con:
            human = SR._human_fields(con, "PO-142054|deposit")
        check({"amount", "pay_type"} <= human, "the moved fields stay the person's (a sync keeps them)")
        L.set_line_state("PO-9|balance", {"request_date": "2026-10-20"}, "seed: payment request workbook")
        L.split_full_line("PO-9", "t")
        check("PO-9|deposit" in L.all_line_states(), "the old balance record a full line reads moves too")
        L.set_line_state("PO-8|full", {"request_date": "2026-10-20", "plan_due": "2026-10-21"}, "t")
        L.set_line_state("PO-7|full", {"request_date": "2026-10-20"}, "t")
        check(L.backfill_plan_due({"PO-8|full": "2026-12-01", "PO-7|full": "2026-10-22"}) == 1
              and L.all_line_states()["PO-8|full"]["plan_due"] == "2026-10-21"
              and L.all_line_states()["PO-7|full"]["plan_due"] == "2026-10-22",
              "backfill gives a due date only to plans that have none")
        L.set_line_state("PO-6|full", {"request_date": "2026-10-20", "plan_due": "2026-10-20"},
                         "seed: payment request workbook")
        SR.sync({"PO-6|full": {"request_date": "2026-10-20", "plan_due": "2026-11-17", "_row": 1}}, [], "t")
        check(L.all_line_states()["PO-6|full"]["plan_due"] == "2026-10-20",
              "the same date in a newer workbook does not re-anchor a plan")
        SR.sync({"PO-6|full": {"request_date": "2026-11-17", "plan_due": "2026-11-17", "_row": 1}}, [], "t")
        check(L.all_line_states()["PO-6|full"]["plan_due"] == "2026-11-17",
              "a new date in the workbook is a new plan")
    L.DB = HERE / "ledger.db"


def test_oct26():
    """Accounts' paid currency and paid amount in AUD (26 Oct 2026)."""
    import seed_from_reference as SR
    check(L.clean("paid_currency", "cny") == "CNY" and L.clean("paid_currency", "") is None,
          "paid currency accepts CNY, blank = automatic")
    try:
        L.clean("paid_currency", "XYZ")
        check(False, "an unknown paid currency is accepted")
    except ValueError:
        pass
    check(L.clean("paid_amount_aud", "3,250.5") == 3250.5, "paid amount (AUD) parsed")
    check(SR._paid_currency("RMB") == "CNY" and SR._paid_currency("Euro") == "EUR"
          and SR._paid_currency("bitcoin") is None, "workbook paid currencies are tidied, unknown ones ignored")
    base = {"source": "auto", "po": "PO-90001", "po_list": ["PO-90001"], "vendor": "X", "state": "WA",
            "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None, "kind": "full",
            "line_id": "PO-90001|full", "amount_auto": 10.0, "due_auto": "2026-10-20"}
    rows, _ = P.merge([base], {"PO-90001|full": {"status": "Paid", "paid_amount": 10.0}}, [], D("2026-10-26"), 4)
    r = rows[0]
    check(r["paid_currency"] == "USD" and r["paid_currency_default"] and r["paid_amount_aud"] is None,
          "paid in the line's currency by default; the AUD cost is left to Accounts")
    rows, _ = P.merge([base], {"PO-90001|full": {"status": "Paid", "paid_amount": 10.0, "paid_currency": "CNY",
                                                 "paid_amount_aud": 2.1}}, [], D("2026-10-26"), 4)
    check((rows[0]["paid_currency"], rows[0]["paid_amount_aud"], rows[0]["paid_aud_default"]) == ("CNY", 2.1, False),
          "what Accounts types wins")
    man = [{"id": 9, "po_refs": "PO-90001", "pay_type": "Customs Brokerage", "currency": "AUD", "amount": 800.0,
            "due_date": None, "status": "Paid", "paid_amount": 800.0}]
    rows, _ = P.merge([], {}, man, D("2026-10-26"), 4)
    check(rows[0]["paid_currency"] == "AUD" and rows[0]["paid_amount_aud"] == 800.0 and rows[0]["paid_aud_default"],
          "an AUD charge paid in AUD fills the AUD column by itself")
    rows, _ = P.merge([base], {}, [], D("2026-10-26"), 4)
    check(rows[0]["paid_currency"] is None and rows[0]["paid_amount_aud"] is None, "nothing paid, nothing shown")


def test_dec15():
    """15 Dec: terms are filed under Retail Pro's supplier names, so an old link may point at
    a spelling that is itself another name now."""
    kl = "Xiamen K-Life Sport Co., Ltd"
    rows = [{"supplier_name": kl, "terms": "30% deposit"}, {"supplier_name": "Iron Master", "terms": "full"}]
    book = T.TermsBook(rows, {"KLife": kl, "Nantong Ironman Sporting Industrial Co Ltd": "Iron Master", kl: "KLife"})
    check(book.match(kl) is rows[0] and book.match("KLife") is rows[0], "K-Life finds its terms both ways")
    check(book.match("Nantong Ironman Sporting Industrial Co Ltd") is rows[1],
          "Iron Master's registered name finds its terms")


def test_dec15_names():
    """15 Dec (Accounts): Iron Bull and Realleader go by the company on their invoices. The
    old names still lead to them, and Iron Bull keeps its 30% deposit."""
    rp = json.loads((HERE / "rp_suppliers.json").read_text(encoding="utf-8"))["suppliers"]
    ov = json.loads((HERE / "overrides.json").read_text(encoding="utf-8"))
    name = P.supplier_namer(rp)
    ib, rl = "Rizhao Pathfer International Trading Company", "REALLEADER SPORTS (SHANDONG) CO., LTD."
    check(all(name(v) == (ib, "Iron Bull") for v in (ib, "Iron Bull", "RIZHAO PIONEER BARBELL & FITNESS INC.")),
          "Iron Bull: the invoice name, and the old names lead to it")
    check(all(name(v) == (rl, "Realleader") for v in (rl, "Real Leader", "Shandong Realleader Fitness Co., Ltd")),
          "Realleader: the invoice name, and the old names lead to it")
    row = {"supplier_name": "Iron bull", "terms": "30% Deposit, 70% to be paid before shipment", "deposit_pct": "30"}
    check(T.TermsBook([row], ov["term_aliases"]).match(ib) is row, "Iron Bull's terms are found under the invoice name")


def test_oct27():
    """27 Oct: K-Life shipment POs are one payment (Rizqi; the bulk order's deposit is
    reallocated to a shipment PO), and timing from scattered history (Rizhao Pioneer)."""
    kl = "Xiamen K-Life Sport Co., Ltd"
    ov = {"bulk_deposit_suppliers": [kl], "term_aliases": {kl: "KLife"}}
    terms = [{"supplier_name": "KLife", "terms": "30% deposit, 70% balance before shipment", "deposit_pct": "30"}]
    ship = {"is_open": True, "stage_raw": "Production-Allocated", "is_approved": True, "supplier": kl,
            "po_date": "2026-10-20", "usd_exact": True, "eta_cin7": "2027-01-09", "ship": {}, "state": "WA"}
    cache = {"pos": {
        "PO-135014": dict(ship, stage_raw="Production-China Stock", po_date="2026-08-21", value_usd=57090.0),
        "PO-142640": dict(ship, value_usd=15858.0), "PO-142641": dict(ship, value_usd=22770.0),
        "PO-142642": dict(ship, value_usd=10470.0),
        "PO-142999": dict(ship, po_date="2026-10-25", value_usd=10000.0)}}
    lines, stats = P.auto_lines(cache, terms, ov, {}, {})
    kinds = {}
    for ln in lines:
        kinds.setdefault(ln["po"], []).append(ln["kind"])
    check(all(kinds[p] == ["full"] for p in ("PO-142640", "PO-142641", "PO-142642", "PO-142999"))
          and not any(ln["review"] for ln in lines if not ln.get("bulk")),
          "K-Life shipment POs are one full payment each, nothing to check (Rizqi, 27 Oct)")
    check(kinds["PO-135014"] == ["deposit"] and [ln for ln in lines if ln["po"] == "PO-135014"][0]["review"],
          "the K-Life bulk order still carries its deposit, flagged for review")
    moved = {"PO-142641|deposit": {"status": "Not Payable", "amount": 17127.0,
                                   "comment": "Allocated from PO-135014"}}
    lines, _ = P.auto_lines(cache, terms, ov, {}, moved)
    check(sorted(ln["kind"] for ln in lines if ln["po"] == "PO-142641") == ["balance", "deposit"],
          "a deposit someone records on a K-Life shipment PO keeps deposit + balance")
    check(P.deposit_pct_of("Full payment less bulk deposit") is None and P.deposit_pct_of("Deposit 30%") == 30,
          "only a payment type that starts with 'Deposit' is a deposit")

    cal = {"deposit_rate": 0.5, "deposit_pos": 4, "deposit_pct": 30.0, "anchor": "etd", "offset_days": -11,
           "n": 12, "mad": 22.5}
    r2 = P._calibrated(T.parse_terms(None), cal)
    check((r2["deposit_pct"], r2["balance_anchor"], r2["balance_offset"]) == (30.0, "eta", -7)
          and "scatter" in r2["rule"], "scattered history (+-22.5 days) does not set the timing; the default does")
    r3 = P._calibrated(T.parse_terms(None), dict(cal, mad=3))
    check((r3["balance_anchor"], r3["balance_offset"]) == ("etd", -11), "consistent history still sets the timing")


def test_oct28():
    """28 Oct (Rizqi): a K-Life bulk deposit is moved by hand to one shipment PO;
    until it is, the shipment POs' payments are flagged."""
    kl = "Xiamen K-Life Sport Co., Ltd"
    common = {"source": "auto", "vendor": kl, "currency": "USD", "flags": [], "assumed_paid": None, "state": "VIC",
              "segment": "Retail"}
    bulk = dict(common, po="PO-135014", po_list=["PO-135014"], line_id="PO-135014|deposit", kind="deposit",
                bulk=True, amount_auto=17127.0, due_auto="2026-08-27")
    ship = [dict(common, po=p, po_list=[p], line_id=f"{p}|full", kind="full", bulk_dep_supplier=True,
                 po_value_usd=v, amount_auto=v, due_auto="2026-12-20", pay_type="Full payment 100%")
            for p, v in (("PO-142640", 15858.0), ("PO-142641", 22770.0), ("PO-142642", 10470.0))]
    paid = {"PO-135014|deposit": {"status": "Paid", "paid_date": "2026-10-13", "paid_amount": 17127.0}}
    rows, _ = P.merge([bulk, *ship], paid, [], D("2026-10-28"), 4)
    by = {r["line_id"]: r for r in rows}
    check(all("17,127.00" in by[f"{p}|full"]["review"] and "not allocated" in by[f"{p}|full"]["review"]
              for p in ("PO-142640", "PO-142641", "PO-142642")),
          "while the bulk deposit is not moved to a shipment PO, every K-Life shipment payment is flagged")
    moved = {**paid, "PO-142641|full": {"bulk_from": "PO-135014"}}
    rows, _ = P.merge([bulk, *ship], moved, [], D("2026-10-28"), 4)
    by = {r["line_id"]: r for r in rows}
    r = by["PO-142641|full"]
    check(r["amount"] == 5643.0 and r["pay_type"] == "Full payment less bulk deposit" and not r.get("review"),
          "the PO the deposit moved to pays the full payment less it (22,770 - 17,127)")
    check(not by["PO-142640|full"].get("review") and not by["PO-142642|full"].get("review")
          and by["PO-142640|full"]["amount"] == 15858.0, "once it is moved, nothing is flagged")
    part = {**paid, "PO-142641|full": {"bulk_from": "PO-135014", "bulk_amount": 10000.0}}
    rows, _ = P.merge([bulk, *ship], part, [], D("2026-10-28"), 4)
    by = {r["line_id"]: r for r in rows}
    check(by["PO-142641|full"]["amount"] == 12770.0 and "7,127.00" in by["PO-142640|full"]["review"],
          "a deposit moved in part leaves the rest flagged")
    rows, _ = P.merge([bulk, *ship], {}, [], D("2026-10-28"), 4)
    check(not any(r.get("review") for r in rows if not r.get("bulk")), "an unpaid bulk deposit flags nothing")
    check(L.clean("bulk_from", "135014") == "PO-135014" and L.clean("bulk_from", "po 135014") == "PO-135014",
          "bulk deposit PO number tidied")
    try:
        L.clean("bulk_from", "the bulk one")
        check(False, "a bulk deposit PO that is not a PO number is accepted")
    except ValueError:
        pass


def test_oct29():
    """29 Oct (Accounts, Arlene): a paid date marks the line Paid."""
    base = {"source": "auto", "po": "PO-91001", "po_list": ["PO-91001"], "vendor": "X", "state": "QLD",
            "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None, "kind": "full",
            "line_id": "PO-91001|full", "amount_auto": 3102.4, "due_auto": "2026-10-13"}
    st = {"request_date": "2026-10-27", "paid_date": "2026-10-27", "paid_amount": 3102.4, "paid_amount_aud": 4447.89}
    rows, _ = P.merge([base], {"PO-91001|full": st}, [], D("2026-10-29"), 4)
    r = rows[0]
    check(r["status"] == "Paid" and r["request_date"] == "2026-10-27" and not r["carried_from"]
          and not r["this_request"] and not r["overdue"],
          "a line with a paid date is Paid on its own run, not carried to the next one")
    rows, _ = P.merge([base], {"PO-91001|full": dict(st, status="For Payment")}, [], D("2026-10-29"), 4)
    check(rows[0]["status"] == "Paid", "the paid date wins over a status left on For Payment")
    rows, _ = P.merge([base], {"PO-91001|full": dict(st, status="Not Payable")}, [], D("2026-10-29"), 4)
    check(rows[0]["status"] == "Not Payable", "Not Payable stays Not Payable")
    man = [{"id": 5, "po_refs": "PO-123515", "pay_type": "Freight Payment", "currency": "USD", "amount": 2500.0,
            "due_date": "2026-10-27", "request_date": "2026-10-27", "status": None, "paid_date": "2026-10-27",
            "paid_amount": 2500.0}]
    rows, _ = P.merge([], {}, man, D("2026-10-29"), 4)
    check(rows[0]["status"] == "Paid" and rows[0]["request_date"] == "2026-10-27", "the same for a line added by hand")


def test_oct30():
    """30 Oct (Rizqi): supplier names with ", " in them; vendors from a list."""
    import build_report as BR
    kl = "Xiamen K-Life Sport Co., Ltd"
    auto = [{"source": "auto", "po": "PO-142641", "po_list": ["PO-142641"], "line_id": "PO-142641|full",
             "kind": "full", "vendor": kl, "currency": "USD", "flags": [], "assumed_paid": None,
             "amount_auto": 1.0, "due_auto": "2026-12-20", "state": "VIC", "segment": "Retail"}]
    man = [{"id": 3, "po_refs": "PO-142641", "pay_type": "Freight Payment", "currency": "USD", "amount": 9.0,
            "due_date": None, "status": None, "vendor": "Mainfreight"}]
    rows, _ = P.merge(auto, {}, man, D("2026-10-30"), 4)
    m = [r for r in rows if r["source"] == "manual"][0]
    check(m["suppliers"] == [kl] and m["supplier"] == kl,
          "a manual line keeps its POs' suppliers as a list (K-Life's name is not split at ', ')")
    check(L.clean("vendor", "Zhejiang Elina Fitness  Technology Co., Ltd")
          == "Zhejiang Elina Fitness Technology Co., Ltd", "pasted non-breaking spaces are tidied")
    cache = {"pos": {"PO-1": {"supplier": kl, "ship": {"forwarder": "Mainfreight"}},
                     "PO-2": {"supplier": "Zhejiang Elina Fitness Technology Co Ltd", "ship": {}}}}
    v = BR.vendor_names(cache, [{"vendor": "Zhejiang Elina Fitness Technology Co., Ltd"},
                                {"vendor": "mainfreight"}, {"vendor": "Intenza"}, {"vendor": ""}])
    # From 1 Dec 2026 the spelling is Retail Pro's where it has the supplier
    # (rp_suppliers.json: Intenza = Healthstream Taiwan Inc, K-Life = Xiamen New-Life).
    check(v == ["Healthstream Taiwan Inc", "Mainfreight", "Xiamen New-Life Sport Co Ltd",
                "Zhejiang Elina Fitness Technology Co Ltd"],
          f"one spelling per vendor, Retail Pro's where it has one: {v}")


def test_nov02():
    """2 Nov (Idelyn, 31 Oct): pay-before-shipment plans, Watson in GBP, USD for supplier payments."""
    base = {"source": "auto", "po": "PO-130210", "po_list": ["PO-130210"], "vendor": "Imbell fitness",
            "state": "VIC", "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None, "kind": "full",
            "line_id": "PO-130210|full", "amount_auto": 17483.6, "due_auto": "2026-11-13", "due_anchor": "eta",
            "etd": "2026-11-03", "etd_estimated": False}
    plan = {"request_date": "2026-11-03", "plan_due": "2026-10-31"}
    rows, _ = P.merge([base], {"PO-130210|full": plan}, [], D("2026-11-02"), 4)
    check(rows[0]["request_date"] == "2026-11-03" and not rows[0].get("replanned_from"),
          "a payment planned before shipment stays when only the arrival slips (Imbell PO-130210)")
    rows, _ = P.merge([dict(base, etd="2026-10-26")], {"PO-130210|full": plan}, [], D("2026-11-02"), 4)
    check(rows[0]["request_date"] == "2026-11-10", "once shipped, the plan still follows a later arrival")
    rows, _ = P.merge([dict(base, etd_estimated=True)], {"PO-130210|full": plan}, [], D("2026-11-02"), 4)
    check(rows[0]["request_date"] == "2026-11-10", "an estimated ETD does not hold the plan back")

    ov = {"special_arrangements": {"Watson Gym Equipment": {"deposit_pct": 25, "anchor": "etd", "offset_days": -7,
                                                            "currency": "GBP", "rule": "25% deposit"}}}
    po = {"is_open": True, "stage_raw": "Production-Allocated", "is_approved": True, "supplier": "Watson Gym Equipment",
          "po_date": "2026-10-15", "value_usd": 9949.25, "usd_exact": True, "eta_cin7": "2027-02-21",
          "ship": {}, "state": "QLD"}
    lines, _ = P.auto_lines({"pos": {"PO-142001": po}}, [], ov, {}, {})
    check(all(ln["currency"] == "GBP" and ln["amount_auto"] == 0.0 and any("invoices in GBP" in f for f in ln["flags"])
              for ln in lines) and len(lines) == 2, "Watson's lines are in GBP, amount from the PI, flagged")
    rows, _ = P.merge(lines, {"PO-142001|deposit": {"amount": 2683.5}}, [], D("2026-11-02"), 4)
    by = {r["kind"]: r for r in rows}
    check(by["deposit"]["amount"] == 2683.5 and by["deposit"]["currency"] == "GBP" and by["balance"]["amount"] == 0.0,
          "a GBP deposit is not taken off a USD PO value")
    check(L.default_currency("Full payment 100%") == "USD" and L.default_currency("Deposit 30%") == "USD"
          and L.default_currency("Customs Brokerage") == "AUD" and L.default_currency("Other") == "AUD",
          "supplier payments added by hand default to USD, charges keep their own currency")


def test_nov06():
    """6 Nov (Idelyn): "%" is each PO's share of the container, by PO value, as in the team's workbook."""
    import build_report as BR
    def ln(po, kind, value, cont, pct):
        return {"source": "auto", "po": po, "po_list": [po], "vendor": "Shandong VOG", "state": "QLD",
                "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None, "kind": kind,
                "line_id": f"{po}|{kind}", "amount_auto": round(value * pct / 100, 2), "due_auto": "2026-11-18",
                "due_anchor": "eta", "po_value_usd": value, "pct": pct, "container": cont}
    lines = [ln("PO-133628", "full", 7421.45, "MSMU2634295 (20GP)", 100),
             ln("PO-133703", "deposit", 9295.0, "MSMU2634295 (20GP)", 20),
             ln("PO-133703", "balance", 9295.0, "MSMU2634295 (20GP)", 80),
             ln("PO-134622", "balance", 4850.0, "CSLU1676775 (20GP)", 70),
             ln("PO-150001", "full", 1000.0, "AAAU1111111 (20GP) / BBBU2222222 (40HC)", 100)]
    rows, _ = P.merge(lines, {}, [], D("2026-11-06"), 4)
    by = {r["line_id"]: r for r in rows}
    check(by["PO-133628|full"]["cont_pct"] == 44.4 and by["PO-133703|balance"]["cont_pct"] == 55.6
          and by["PO-133703|deposit"]["cont_pct"] == 55.6,
          "two POs in MSMU2634295: 44% / 56% by PO value, deposit and balance alike (the Excel's .44 / .56)")
    check(by["PO-134622|balance"]["cont_pct"] == 100.0, "a PO alone in its container is 100%")
    check(by["PO-150001|full"]["cont_pct"] is None, "a PO split over two containers gets no share")
    check(by["PO-133703|balance"]["pct"] == 80, "the payment-terms percentage is kept for the payment type")
    vals = BR._cell_values(by["PO-133628|full"])
    check(vals["_pct"] == 0.444, "the exports' % column carries the container share")


def test_nov13():
    """13 Nov: paid records of POs the register does not list (voided PO-137608, POs received
    before the archive began) show from the ledger; one seeded "100% paid" row shows once."""
    import build_report as BR
    seed = {"status": "Paid", "paid_date": "2026-09-15", "paid_amount": 8454.0, "seed_key": "reference row 737",
            "vendor_entity": "Shandong Vog Sports Products Co. Ltd", "comment": "Full payment, accessories VOG"}
    states = {"PO-137608|deposit": dict(seed), "PO-137608|balance": dict(seed),
              "PO-127943|deposit": {"status": "Paid", "paid_date": "2026-06-30", "amount": 5370.0,
                                    "paid_amount": 5370.0, "seed_key": "reference row 794"},
              "PO-127943|balance": {"status": "Paid", "paid_date": "2026-08-11", "amount": 13530.0,
                                    "paid_amount": 13530.0, "seed_key": "reference row 795"},
              "PO-133700|balance": {"status": "Paid", "paid_date": "2026-11-10", "paid_amount": 11232.0},
              "PO-140000|deposit": {"request_date": "2026-11-17", "amount": 50.0},
              "PO-150000|full": {"status": "Paid", "paid_date": "2026-10-01"}}
    auto = [{"po": "PO-133700", "line_id": "PO-133700|balance"}]
    snaps = [{"po": "PO-150000", "line_id": "PO-150000|full"}]
    cache = {"pos": {"PO-127943": {"supplier": "Zhejiang Elina", "branch": "Yagoona Branch + NSW DC", "state": "NSW",
                                   "stage": "Received", "is_open": False, "value_usd": 18900.0}}}
    un = {u["line_id"]: u for u in BR.unlisted_records(states, auto, snaps, cache)}
    check(set(un) == {"PO-137608|balance", "PO-127943|deposit", "PO-127943|balance"},
          "only paid records with no live line and nothing archived are added")
    vog = un["PO-137608|balance"]
    check(vog["kind"] == "full" and vog["pay_type"] == "Full payment" and vog["amount_auto"] == 8454.0
          and vog["vendor"] == "Shandong Vog Sports Products Co. Ltd" and vog["flags"],
          "a seeded 100%-paid row under deposit + balance shows once, from the record, when Cin7 data is gone")
    check(un["PO-127943|deposit"]["branch"] == "Yagoona Branch + NSW DC" and un["PO-127943|balance"]["amount_auto"] == 13530.0
          and not un["PO-127943|balance"]["flags"], "a received PO keeps its two payments and its Cin7 details")
    closed = BR.closed_archive(list(un.values()), auto, cache)
    rows, _ = P.merge(closed, states, [], D("2026-11-13"), 4)
    by = {r["line_id"]: r for r in rows}
    check(by["PO-137608|balance"]["status"] == "Paid" and by["PO-137608|balance"]["paid_amount"] == 8454.0
          and by["PO-137608|balance"]["comment"] == "Full payment, accessories VOG"
          and sum(r["paid_amount"] or 0 for r in rows if r["po"] == "PO-137608") == 8454.0,
          "PO-137608 shows paid USD 8,454 once, with Accounts' comment")
    check(by["PO-127943|deposit"]["stage"] == "Received"
          and "PO closed in Cin7 - kept from the payment record" in by["PO-127943|deposit"]["flags"],
          "a received PO's lines are marked as kept from the payment record")
    check(BR.closed_archive([dict(un["PO-127943|deposit"])], [], {"pos": {"PO-127943": {"is_open": True,
                                                                                        "stage": "Bulk"}}})[0]["flags"][-1]
          .startswith("PO not in the payment plan"), "an open PO outside the plan is not called closed")


def test_nov13_check_point():
    """13 Nov (Phoenix): Iron Master's PRO90-V2 tooling credit, USD 5.26 a unit on the
    first 3,000 units, is a CHECK on every payment line of a PO that carries the SKU."""
    ov = json.loads((HERE / "overrides.json").read_text(encoding="utf-8"))
    check(any(c["sku"] == "CBT-PRO90-V2" and c["credit_usd_per_unit"] == 5.26 for c in ov.get("check_points") or []),
          "the PRO90-V2 check point is in overrides.json")
    cp = [{"sku": "CBT-PRO90-V2", "supplier": "Iron Master", "label": "PRO90-V2 tooling credit",
           "credit_usd_per_unit": 5.26, "rule": "first 3,000 units"}]
    terms = [{"supplier_name": "Iron Master", "terms": "30% deposit, 70% balance before shipment",
              "deposit_pct": "30", "basis": "ETD"}]
    def po(sup, lines, stage="Production-Allocated"):
        return {"is_open": True, "stage_raw": stage, "is_approved": True, "supplier": sup, "po_date": "2026-11-01",
                "value_usd": 20000.0, "usd_exact": True, "eta_cin7": "2027-01-20", "ship": {}, "state": "WA",
                "lines": lines}
    cache = {"pos": {
        "PO-90001": po("Iron Master", [["CBT-PRO90-V2", "Trainer V2", 50.0, 0, 0],
                                       ["CBT-PRO90-Jammers-V2", "Jammer Arms V2", 25.0, 0, 0]]),
        "PO-90002": po("Iron Master", [["CBT-PRO90-v1.1", "Trainer", 10.0, 0, 0]]),
        "PO-90003": po("Iron Master", [["CBT-PRO90-V2", "Trainer V2", 50.0, 0, 0]], stage="Production-China Stock"),
        "PO-90004": po("BODYLONGER FITNESS EQUIPMENT CO.,LTD", [["CBT-PRO90-V2", "Trainer V2", 5.0, 0, 0]])}}
    lines, _ = P.auto_lines(cache, terms, {"check_points": cp}, {}, {})
    by = {}
    for ln in lines:
        by.setdefault(ln["po"], []).append(ln)
    check(len(by.get("PO-90001", [])) == 2 and all("USD 5.26 x 50 = USD 263.00" in ln["check_point"]
                                                   and any("USD 263.00" in f for f in ln["flags"])
                                                   for ln in by["PO-90001"]),
          "every payment line of a PO with 50 x CBT-PRO90-V2 carries the USD 263.00 credit check (accessories not counted)")
    check(not any(ln.get("check_point") for p in ("PO-90002", "PO-90004") for ln in by.get(p, [])),
          "the v1.1 trainer and another supplier's PO are not flagged")
    check("PO-90003" not in by, "Iron Master's bulk (China stock) order stays out of the list")
    rows, _ = P.merge(by["PO-90001"], {}, [], D("2026-11-13"), 4)
    check(all(r["review"].startswith("PRO90-V2 tooling credit") for r in rows), "unpaid lines show CHECK (purple)")
    rows, _ = P.merge(by["PO-90001"], {"PO-90001|deposit": {"status": "Requested", "request_date": "2026-11-17"},
                                       "PO-90001|balance": {"paid_date": "2026-11-10"}}, [], D("2026-11-13"), 4)
    check(all(not r.get("review") and any("USD 263.00" in f for f in r["flags"]) for r in rows),
          "once requested or paid the CHECK clears, the note stays under Checks")


def test_nov16():
    """16 Nov (Idelyn): a line paid with no request date saved stays in the pay run of its
    paid date (PO-144008 deposit, planned for and paid 10 Nov, had dropped out of that run)."""
    po = {"source": "auto", "po": "PO-144008", "po_list": ["PO-144008"], "vendor": "Watson Gym Equipment",
          "state": "VIC", "segment": "Commercial", "currency": "GBP", "flags": [], "assumed_paid": None,
          "kind": "deposit", "line_id": "PO-144008|deposit", "amount_auto": 0.0, "due_auto": "2026-11-03",
          "due_anchor": "order"}
    rows, _ = P.merge([po], {"PO-144008|deposit": {"amount": 174.65}}, [], D("2026-11-09"), 4)
    check(rows[0]["request_date"] == "2026-11-10" and rows[0]["status"] == "For Payment"
          and not rows[0]["request_from_paid"], "unpaid: the app plans the deposit for the 10 Nov run")
    st = {"amount": 174.65, "paid_date": "2026-11-10", "paid_amount": 174.65}
    rows, _ = P.merge([po], {"PO-144008|deposit": st}, [], D("2026-11-16"), 4)
    r = rows[0]
    check(r["status"] == "Paid" and r["request_date"] == "2026-11-10" and r["request_from_paid"]
          and r["request_stored"] == "" and not r["carried_from"] and not r["this_request"],
          "paid 10 Nov with no request date saved: shown under the 10 Nov run, nothing stored")
    rows, _ = P.merge([dict(po, line_id="PO-141337|balance", po="PO-141337", kind="balance", currency="USD",
                            due_auto="2026-12-01", due_anchor="eta")],
                      {"PO-141337|balance": {"paid_date": "2026-11-11"}}, [], D("2026-11-16"), 4)
    check(rows[0]["request_date"] == "2026-11-10", "paid on a Wednesday: the Tuesday run before it")
    rows, _ = P.merge([po], {"PO-144008|deposit": dict(st, request_date="2026-11-03")}, [], D("2026-11-16"), 4)
    check(rows[0]["request_date"] == "2026-11-03" and not rows[0]["request_from_paid"],
          "a saved request date always wins")
    man = [{"id": 9, "po_refs": "PO-137130", "pay_type": "Customs Brokerage", "currency": "AUD", "amount": 1292.0,
            "due_date": "2026-11-19", "request_date": None, "status": None, "paid_date": "2026-11-13"}]
    rows, _ = P.merge([], {}, man, D("2026-11-16"), 4)
    check(rows[0]["request_date"] == "2026-11-12", "an AUD charge paid on a Friday: the Thursday run before it")
    rows, _ = P.merge([po], {"PO-144008|deposit": {"status": "Paid", "amount": 174.65}}, [], D("2026-11-16"), 4)
    check(rows[0]["request_date"] is None, "Paid with no paid date: no run is made up")


def test_nov17():
    """17 Nov (Idelyn): the forwarder ETA comes from the Order Department's Cin7 notes,
    read at each refresh. Monday's 12:05 refresh had shifted the Shipment Schedule's
    Thursday reading by Cin7's ETA change, which went wrong when the buffer changed."""
    import update_cache as U
    hdr = "{} - Dynamo Fitness Order Department  \r\n"
    notes = {
        "PO-133628": (hdr.format("16 Nov 2026 8:59 am") + "As per MF update report 16 Nov\r\nETA 29 Nov 2026, without buffer\r\n\r\n"
                      + hdr.format("12 Nov 2026 5:31 pm") + "As per MF update report 12 Nov, no change\r\n\r\n"
                      + hdr.format("9 Nov 2026 9:42 am") + "As per MF update report 9 Nov\r\n"
                      "ETA 29 Nov 2026 + 7 days buffer = ETA 6 Dec 2026\r\n"),
        "PO-135781": (hdr.format("16 Nov 2026 8:59 am") + "As per Ice Cargo update report 16 Nov\r\nETA 19 Nov 2026, without buffer\r\n\r\n"
                      + hdr.format("12 Nov 2026 5:35 pm") + "As per Ice Cargo update report 12 Nov\r\nETA 21 Nov 2026, without buffer\r\n\r\n"
                      + hdr.format("21 Sep 2026 12:39 pm") + "ready Oct 23 + 5 weeks= Nov 27  + 10 days = ETA Dec 7\r\n"),
        "PO-140373": (hdr.format("16 Nov 2026 8:52 am") + "As per MF update report 16 Nov, no change\r\n\r\n"
                      + hdr.format("12 Nov 2026 5:35 pm") + "As per MF update report 12 Nov\r\n"
                      "ETA 10 Dec 2026 + 7 days buffer = ETA 17 Dec 2026\r\n\r\n"
                      + hdr.format("13 Oct 2026 2:59 pm") + "ETD about mid nov + 6 weeks + 10 days = ETA 9 Jan\r\n"),
        "PO-140378": (hdr.format("16 Nov 2026 8:52 am") + "As per MF update report 16 Nov, no change\r\n\r\n"
                      + hdr.format("12 Nov 2026 5:35 pm") + "As per MF update report 12 Nov\r\n"
                      "ETA 27 Dec 2026 + 7 days buffer = ETA 4 Jan 2026\r\n\r\n"
                      + hdr.format("5 Oct 2026 9:27 am") + "ETD about mid nov + 7 weeks + 10 days = ETA 18 Jan\r\n"),
    }
    # Cin7's own ETA on 16 Nov, and the Shipment Schedule's Thu 12 Nov 14:00 reading.
    live = {"PO-133628": ("2026-12-02", "2026-11-29", "2026-12-06"), "PO-135781": ("2026-11-22", "2026-11-27", "2026-12-07"),
            "PO-140373": ("2026-12-17", "2027-01-09", "2027-01-09"), "PO-140378": ("2027-01-04", "2027-01-18", "2027-01-18")}
    want = {"PO-133628": "2026-11-29", "PO-135781": "2026-11-19", "PO-140373": "2026-12-10", "PO-140378": "2026-12-27"}
    def po(ref, note=True):
        cin7, s_port, s_eta = live[ref]
        r = {"is_open": True, "stage_raw": "On Its Way", "is_approved": True, "supplier": "X", "po_date": "2026-10-02",
             "eta_cin7": cin7, "value_usd": 100.0, "usd_exact": True, "state": "WA",
             "ship": {"eta_shipper": s_port, "eta": s_eta}}
        if note:
            r["notes_eta"] = U.notes_eta(notes[ref])
        return r
    old, _ = P.auto_lines({"pos": {ref: po(ref, note=False) for ref in want}}, [], {}, {}, {})
    check({ln["po"]: ln["eta_port"] for ln in old} == {"PO-133628": "2026-11-25", "PO-135781": "2026-11-12",
                                                       "PO-140373": "2026-12-17", "PO-140378": "2027-01-04"},
          "the old bridge (Thursday reading + Cin7 shift) gives the wrong dates Idelyn saw")
    lines, _ = P.auto_lines({"pos": {ref: po(ref) for ref in want}}, [], {}, {}, {})
    got = {ln["po"]: ln["eta_port"] for ln in lines}
    check(got == want, f"forwarder ETA = the latest Cin7 note (got {got})")
    check(all(not any("moved" in f for f in ln["flags"]) for ln in lines),
          "Cin7's ETA 3 days after a 'without buffer' note (2 Dec vs 29 Nov) is not a move")
    check(next(ln for ln in lines if ln["po"] == "PO-140373")["eta_note"] == "2026-11-12T17:35",
          "the note the ETA came from is on the line (a 'no change' note keeps the one before)")
    # From 26 Nov the ETA is kept in Retail Pro: Cin7's ETA moves, no new note.
    p = po("PO-140373")
    p["notes_eta"]["cin7_base"] = U.cin7_base({}, p["notes_eta"], "2026-12-17")
    p["eta_cin7"] = "2026-12-24"
    p["notes_eta"]["cin7_base"] = U.cin7_base(p["notes_eta"], dict(p["notes_eta"]), "2026-12-24")
    check(p["notes_eta"]["cin7_base"] == "2026-12-17", "a move away from the note keeps the base")
    ln = P.auto_lines({"pos": {"PO-140373": p}}, [], {}, {}, {})[0][0]
    check(ln["eta_port"] == "2026-12-17" and any("after the last ETA note" in f for f in ln["flags"]),
          "Cin7's ETA moved a week after the last note: the forwarder ETA follows it, flagged")
    # PO-137126: note "ETD Nov 13 + 4 weeks = Dec 11 + 10 days = ETA Dec 21", Cin7 14 Dec since
    # September. First read: the base is Cin7 as it stands, so nothing has moved (17 Nov live: it
    # had moved the balance from the 1 Dec run to 24 Nov).
    n = U.notes_eta(hdr.format("18 Sep 2026 3:51 am") + "ready Nov 6, ETD Nov 13 + 4 weeks = Dec 11 + 10 days = ETA Dec 21\r\n")
    n["cin7_base"] = U.cin7_base({"eta_port": "2026-12-11", "stamp": n["stamp"]}, n, "2026-12-14")
    p = dict(po("PO-140373"), eta_cin7="2026-12-14", notes_eta=n)
    ln = P.auto_lines({"pos": {"PO-137126": p}}, [], {}, {}, {})[0][0]
    check(ln["eta_port"] == "2026-12-11" and not any("moved" in f for f in ln["flags"]),
          "Cin7's ETA never matched the note: the note's port ETA stands")
    # The note went in at 08:59 and Cin7's ETA (6 Dec -> 2 Dec) at 11:50 (PO-133628, 16 Nov):
    # a refresh in between must not read the field change as a move.
    n1 = U.notes_eta(notes["PO-133628"])
    n1["cin7_base"] = U.cin7_base({"stamp": "2026-11-12T17:31", "cin7_base": "2026-12-06"}, n1, "2026-12-06")
    n2 = U.notes_eta(notes["PO-133628"])
    n2["cin7_base"] = U.cin7_base(n1, n2, "2026-12-02")
    check(n1["cin7_base"] == "2026-12-06" and n2["cin7_base"] == "2026-12-02",
          "Cin7 agreeing with the note again resets the base")
    ln = P.auto_lines({"pos": {"PO-133628": dict(po("PO-133628"), notes_eta=n2)}}, [], {}, {}, {})[0][0]
    check(ln["eta_port"] == "2026-11-29", "PO-133628 stays at the note's 29 Nov")
    p = po("PO-140373")
    p["notes_eta"] = U.notes_eta("17 Nov 2026 9:00 am - Retail Pro  \r\nRetail Pro PO-MLG1201\r\n")
    ln = P.auto_lines({"pos": {"PO-140373": p}}, [], {}, {}, {})[0][0]
    check(ln["eta_port"] is None and any("Cin7 ETA used" in f for f in ln["flags"]),
          "notes with no ETA: Cin7's ETA is used, flagged, never the Shipment Schedule's old reading")
    check(U.notes_eta(None) == {"eta_port": None, "eta": None, "stamp": None, "etd": None}, "no notes at all")


def test_nov24():
    """24 Nov (Idelyn, TRDU9243264): a container's "%" shares add up to exactly 100.0%;
    rounding each PO on its own showed 4 + 16 + 6 + 33 + 40 = 99%."""
    import build_report as BR
    s = P.shares_to_100({"PO-1": 1.0, "PO-2": 1.0, "PO-3": 1.0})
    check(sorted(s.values()) == [33.3, 33.3, 33.4] and round(sum(s.values()), 1) == 100.0,
          "three equal POs: 33.3 / 33.3 / 33.4, not 99.9%")
    s = P.shares_to_100({f"PO-{i}": 5.0 for i in range(6)})
    check(sorted(s.values()) == [16.6, 16.6, 16.7, 16.7, 16.7, 16.7], "six equal POs: 100.0%, not 100.2%")
    s = P.shares_to_100({"PO-A": 7421.45, "PO-B": 9295.0})
    check(s == {"PO-A": 44.4, "PO-B": 55.6}, "a clean split is left as it was (44.4 / 55.6)")
    s = P.shares_to_100({"PO-A": 100.0, "PO-B": 300.0, "PO-C": 1.0})
    check(s == {"PO-A": 24.9, "PO-B": 74.8, "PO-C": 0.3},
          "the leftover tenth goes to the share that lost the most to rounding (0.2 -> 0.3, not 99.9%)")
    check(P.shares_to_100({"PO-A": 0.0}) == {} and P.shares_to_100({}) == {}, "no value, no share")

    def ln(po, kind, value):
        return {"source": "auto", "po": po, "po_list": [po], "vendor": "Nantong", "state": "QLD",
                "segment": "Retail", "currency": "USD", "flags": [], "assumed_paid": None, "kind": kind,
                "line_id": f"{po}|{kind}", "amount_auto": value, "due_auto": "2026-12-01",
                "due_anchor": "eta", "po_value_usd": value, "pct": 100, "container": "TRDU9243264 (20GP)"}
    lines = [ln("PO-1", "full", 1000.0), ln("PO-2", "full", 1000.0), ln("PO-3", "deposit", 1000.0),
             ln("PO-3", "balance", 1000.0)]
    rows, _ = P.merge(lines, {}, [], D("2026-11-24"), 4)
    by = {r["line_id"]: r for r in rows}
    per_po = {r["po"]: r["cont_pct"] for r in rows}
    check(round(sum(per_po.values()), 1) == 100.0 and by["PO-3|deposit"]["cont_pct"] == by["PO-3|balance"]["cont_pct"],
          "the register's shares of one container add up to 100.0%, deposit and balance alike")
    check(BR._cell_values(by["PO-1|full"])["_pct"] in (0.333, 0.334), "the exports carry the one-decimal share")


def test_dec01():
    """1 Dec (Arlene / Idelyn): one-line ETA notes from 30 Nov, and Watson under its Retail Pro name."""
    import update_cache as U
    note = ("30 Nov 2026 10:44 am - Elrina Zhang\n"
            "As per Ice Cargo update report 30 Nov, ETA 10 Dec 2026 without buffer.\n"
            "23 Nov 2026 9:25 am - Dynamo Fitness Order Department  \n"
            "As per Ice Cargo update report 23 Nov\n"
            "ETA 9 Dec 2026 + 7 days buffer = ETA 16 Dec 202\n")
    got = U.notes_eta(note)
    check(got["eta_port"] == "2026-12-10" and got["eta"] == "2026-12-10",
          "the report date (30 Nov) on a one-line note is not the forwarder ETA (PO-134899: 10 Dec)")
    old = ("23 Nov 2026 9:25 am - Dynamo Fitness Order Department  \n"
           "As per Ice Cargo update report 23 Nov\nETA 9 Dec 2026 + 7 days buffer = ETA 16 Dec 2026\n")
    check(U.notes_eta(old)["eta_port"] == "2026-12-09" and U.notes_eta(old)["eta"] == "2026-12-16",
          "the two-line note keeps its forwarder ETA and buffered ETA")
    buf = ("30 Nov 2026 10:00 am - Elrina Zhang\n"
           "As per MF update report 30 Nov, ETA 3 Dec 2026 + 7 days buffer = ETA 10 Dec 2026\n")
    check(U.notes_eta(buf)["eta_port"] == "2026-12-03" and U.notes_eta(buf)["eta"] == "2026-12-10",
          "a one-line note with a buffer keeps the pre-buffer ETA")

    ov = {"special_arrangements": {"Watson Gym Equipment": {"deposit_pct": 25, "anchor": "etd", "offset_days": -7,
                                                            "currency": "GBP", "rule": "25% deposit"}}}
    po = {"is_open": True, "stage_raw": "Production-Allocated", "is_approved": True,
          "supplier": "Watson Gym Equipment Ltd", "po_date": "2026-11-26", "value_usd": 657.0, "usd_exact": True,
          "eta_cin7": "2027-02-22", "ship": {}, "state": "NSW"}
    lines, _ = P.auto_lines({"pos": {"PO-YAG6663": po}}, [], ov, {}, {})
    check(len(lines) == 2 and all(ln["currency"] == "GBP" for ln in lines),
          "Watson's GBP arrangement reaches a PO raised under \"Watson Gym Equipment Ltd\" (PO-YAG6663)")
    other = dict(po, supplier="Impulse Qingdao Health Tech Co Ltd")
    lines, _ = P.auto_lines({"pos": {"PO-SOM6670": other}}, [], ov, {}, {})
    check(all(ln["currency"] == "USD" for ln in lines), "another supplier does not pick up Watson's arrangement")


def test_dec01_names():
    """1 Dec (Rizqi): one supplier name, Retail Pro's, in the register and its filter."""
    import build_report as BR
    rp = [{"name": "Xiamen K-Power Trading Co Ltd", "preferred_name": "Kpower"},
          {"name": "Watson Gym Equipment Ltd", "preferred_name": "Watson"},
          {"name": "Nantong Ironman Sporting Industrial Co Ltd", "preferred_name": "Iron Master"},
          {"name": "Shandong Realleader Fitness Co., Ltd", "preferred_name": "Realleader"},
          {"name": "Nantong Ruiming Supply Chain Co., Ltd.", "preferred_name": "Lancentfit"}]
    name = P.supplier_namer(rp)
    check(name("Kpower") == ("Xiamen K-Power Trading Co Ltd", "Kpower")
          and name("Xiamen K-Power Trading Co Ltd")[0] == "Xiamen K-Power Trading Co Ltd",
          "Cin7's Kpower and Retail Pro's Xiamen K-Power are one supplier, under Retail Pro's name")
    check(name("Watson Gym Equipment")[0] == "Watson Gym Equipment Ltd"
          and name("NANTONG RUIMING SUPPLY CHAIN CO.,LTD.")[0] == "Nantong Ruiming Supply Chain Co., Ltd."
          and name("Real Leader")[0] == "Shandong Realleader Fitness Co., Ltd",
          "spelling, case and spacing variants find the Retail Pro supplier")
    check(name("Iron Master Commercial in Stock") == ("Iron Master Commercial in Stock", "")
          and name("Ice Cargo") == ("Ice Cargo", ""),
          "a different vendor that shares words, and a forwarder, keep their own names")
    saved = BR.rp_namer
    BR.rp_namer = lambda: name
    try:
        rows = BR.one_name_per_supplier([
            {"source": "auto", "supplier": "Kpower", "vendor_entity": "Kpower", "vendor": "Kpower"},
            {"source": "auto", "supplier": "Xiamen K-Power Trading Co Ltd", "vendor_entity": "Xiamen K-Power Trading Co Ltd"},
            {"source": "manual", "supplier": "Kpower, Watson Gym Equipment", "suppliers": ["Kpower", "Watson Gym Equipment"],
             "vendor_entity": "Ice Cargo", "vendor": "Ice Cargo"}])
    finally:
        BR.rp_namer = saved
    check(rows[0]["supplier"] == rows[1]["supplier"] == "Xiamen K-Power Trading Co Ltd"
          and rows[2]["suppliers"] == ["Xiamen K-Power Trading Co Ltd", "Watson Gym Equipment Ltd"]
          and rows[2]["vendor_entity"] == "Ice Cargo" and "Kpower" in rows[0]["supplier_aka"],
          "the register shows one name per supplier; the short name stays searchable")


def test_dec14():
    """14 Dec (Idelyn): the morning's Retail Pro ETA edits reached po-gateway's copy
    after the 12:05 refresh, under their earlier edit times; the app kept 7 Dec's dates."""
    import update_cache as U
    import cin7_client as C

    class Fake:
        def paginate(self, endpoint, params):
            assert "estimatedDeliveryDate" in params["fields"]
            yield {"reference": "PO-137233", "estimatedDeliveryDate": "2026-12-29T04:00:00Z",
                   "internalComments": "14 Dec 2026 9:51 am - Elrina Zhang\nAs per Ice Cargo update report 14 Dec,"
                                       " ETA 26 Dec 2026 without buffer\n7 Dec 2026 10:13 am - Elrina Zhang\n"
                                       "As per Ice Cargo update report 7 Dec, ETA 20 Dec 2026 without buffer\n"}
    # As the 12:05 run left it: 7 Dec note, Cin7 ETA 23 Dec, and the PO not in the
    # modified-since pull - so its Cin7 ETA would have stayed 23 Dec.
    cache = {"meta": {}, "pos": {"PO-137233": {
        "is_open": True, "eta_cin7": "2026-12-23",
        "notes_eta": {"eta_port": "2026-12-20", "eta": "2026-12-20", "stamp": "2026-12-07T10:13",
                      "etd": None, "cin7_base": "2026-12-23"}}}}
    log = []
    meta = U.read_notes(Fake(), cache, log)
    row = cache["pos"]["PO-137233"]
    check(row["eta_cin7"] == "2026-12-29" and meta["eta_caught_up"] == 1,
          "the notes read brings Cin7's ETA up to date for every open PO")
    check(row["notes_eta"]["eta_port"] == "2026-12-26" and row["notes_eta"]["cin7_base"] == "2026-12-29",
          "the 14 Dec note gives the forwarder ETA, measured from Cin7's current ETA")
    fd = P.forwarder_dates(row)
    check(str(fd["eta_port"]) == "2026-12-26" and fd["shifted"] == 0 and str(fd["eta_cin7"]) == "2026-12-29",
          "register: ETA (Forwarder) 26/12, ETA (CIN7) 29/12, not shifted")
    check(U.WATERMARK_OVERLAP_H >= 48, "the modified-since pull re-reads days, not hours, behind the watermark")

    class R:
        def __init__(self, code, headers=None):
            self.status_code, self.headers, self.text = code, headers or {}, "Calls are limited"
        def json(self):
            return [{"ok": 1}]
    replies, waits = [R(429), R(429, {"Retry-After": "5"}), R(200)], []
    saved = (C.requests.get, C.time.sleep)
    C.requests.get = lambda *a, **k: replies.pop(0)
    C.time.sleep = waits.append
    try:
        got = C.Cin7Client("u", "p", "https://x").get("Products")
    finally:
        C.requests.get, C.time.sleep = saved
    check(got == [{"ok": 1}] and waits[0] >= 60 and waits[1] >= 4,
          "HTTP 429 waits out Cin7's per-minute limit (Fri 11 Dec 08:05 refresh gave up after ~30 s)")


def test_dec14_costs():
    """14 Dec (Phoenix: Retail Pro for everything): cost USD from Retail Pro's product
    cards through po-gateway; Cin7's costUSD, frozen at the cut-over, only where
    Retail Pro has none - read once and kept, not on every refresh."""
    import update_cache as U
    import cin7_client as C

    class Fake:
        def __init__(self, rp):
            self.rp, self.cin7_reads = rp, 0
        def get(self, endpoint, params=None, retries=5):
            assert endpoint == "RetailProProductCosts" and retries == 1
            if self.rp is None:
                raise C.Cin7Error("CIN7 GET RetailProProductCosts failed: HTTP 503")
            return {"count": len(self.rp), "rows": self.rp}
    saved = U.fetch_products_usd
    def cin7(client):
        client.cin7_reads += 1
        return {"HG2100XP": 225.0, "OLD-ONLY": 50.0}
    U.fetch_products_usd = cin7
    try:
        rows = [{"sku": "hg2100xp", "costUsd": "230.00"}, {"sku": "PPF-752", "costUsd": None},
                {"sku": "0192", "costUsd": "0.00"}, {"sku": "NEW-RP", "costUsd": "12.5"}]
        f, cache = Fake(rows), {"meta": {}}
        costs, rp = U.usd_costs(f, cache)
        check(costs == {"HG2100XP": 230.0, "OLD-ONLY": 50.0, "NEW-RP": 12.5} and f.cin7_reads == 1,
              "Retail Pro's cost USD wins; Cin7's only for a code Retail Pro has none for; blank/0 is no cost")
        costs, rp = U.usd_costs(f, cache)
        check(f.cin7_reads == 1, "Cin7's frozen costUSD is read once and kept, not on every refresh")
        f.rp = None
        costs, rp = U.usd_costs(f, cache)
        check(rp is None and costs == {"HG2100XP": 225.0, "OLD-ONLY": 50.0} and f.cin7_reads == 1,
              "gateway route not there yet (503): the kept Cin7 costUSD, as before")
    finally:
        U.fetch_products_usd = saved


def test_dec16():
    """16 Dec (Elrina): PO-137233, USD, request date typed as Thu 17 Dec kept showing
    Tue 22 Dec. Only a date that has passed moves to the next pay run."""
    ln = {"line_id": "PO-137233|full", "po": "PO-137233", "kind": "full", "source": "auto",
          "currency": "USD", "amount_auto": 22077.2, "due_auto": "2026-12-16",
          "etd": "2026-11-28", "vendor": "Imbell"}
    def show(today, req, status=None):
        st = {ln["line_id"]: {"request_date": req, "plan_due": "2026-12-16", "status": status}}
        return P.merge([dict(ln)], st, [], D(today))[0][0]
    for today in ("2026-12-16", "2026-12-17"):
        r = show(today, "2026-12-17")
        check(r["request_date"] == "2026-12-17" and not r["carried_from"] and r["status"] == "For Payment"
              and r["this_request"], f"on {today}: the typed Thu 17 Dec is shown as typed, still to pay")
    r = show("2026-12-18", "2026-12-17")
    check(r["request_date"] == "2026-12-22" and r["carried_from"] == "2026-12-17",
          "17 Dec passed and not paid: moves to Tue 22 Dec")
    r = show("2026-12-16", "2026-12-15")
    check(r["request_date"] == "2026-12-22" and r["carried_from"] == "2026-12-15",
          "the missed 15 Dec run still moves to 22 Dec")
    r = show("2026-12-16", "2026-12-17", "Requested")
    check(r["request_date"] == "2026-12-17" and r["this_request"],
          "sent to Accounts for 17 Dec: stays in the current batch")
    check(not show("2026-12-18", "2026-12-17", "Requested")["this_request"],
          "sent for a date that has passed: not in the next batch")


def test_dec17_po_link():
    """17 Dec (Rey): the PO link opened Cin7, which the team no longer has; a PO raised
    in Retail Pro (PO-MLG6690) has no Cin7 id at all. Links find the PO in Retail Pro."""
    import build_report as B
    t = B.load_overrides().get("po_url_template") or ""
    check(t.startswith("https://retailpro.dynamofitness.au/") and t.count("{ref}") == 1,
          "the PO link searches Retail Pro by PO number")
    page = HERE.parent / "server" / "templates" / "dashboard.html"
    if page.exists():                     # not in the container's Outputs mount
        html = page.read_text(encoding="utf-8")
        check("META.po_url_template" in html and "cin7_url_template" not in html
              and "go.cin7.com" not in html, "the page has no Cin7 link left")


def main() -> int:
    for fn in (test_request_days, test_po_list, test_terms, test_merge, test_ledger, test_uat_rules, test_uat_13oct,
               test_oct15, test_uat_16oct, test_oct26, test_oct27, test_oct28, test_oct29, test_oct30, test_nov02,
               test_nov06, test_nov13, test_nov13_check_point, test_nov16, test_nov17, test_nov24, test_dec01,
               test_dec01_names, test_dec14, test_dec14_costs, test_dec15, test_dec15_names, test_dec16,
               test_dec17_po_link, test_data):
        print(fn.__name__)
        fn()
    print(f"\n{'FAILED' if FAILS else 'OK'}: {len(FAILS)} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
