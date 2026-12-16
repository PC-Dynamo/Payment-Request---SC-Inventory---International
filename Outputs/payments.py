#!/usr/bin/env python3
"""
payments.py - open POs + payment terms -> payment lines; ledger merged on top.

Two steps, deliberately separate:

  auto_lines(cache, ...)   Cin7-derived. One line per payment milestone of every
                           open international PO (deposit / balance / full).
                           Rebuilt on each refresh (Fri 08:05 + Mon 12:05 AWST).
  merge(auto, ledger, day) Today-dependent. Applies what people recorded, works
                           out each line's payment-request date and status, and
                           adds the manual (AUD) lines. Runs on every page load,
                           so the list is right on a Wednesday as well.

Pay runs: Tuesday for supplier payments and USD freight, Thursday for AUD
charges. A line joins the last pay run on or before it falls due - or the next
run if that has already passed (overdue lines are never dropped).
"""
from __future__ import annotations

import datetime as dt
import re

import masters as M
import terms as T

# Pay runs, as the team actually runs them (payment workbook, Jul-Oct 2026):
# supplier payments and USD freight go in the TUESDAY run (339 of 342 rows),
# AUD document / handling charges in the THURSDAY run (230 of 238 rows).
# The app's data refresh (Fri 08:05 + Mon 12:05 AWST, after the Cin7 ETA updates)
# is a separate schedule.
PAY_WEEKDAYS = {"USD": (1,), "GBP": (1,), "EUR": (1,), "AUD": (3,)}
DEFAULT_PAY_WEEKDAYS = (1,)
# Bulk orders sitting in China are the General Planning app's flow: no vessel,
# no ETA, and the shipment POs later allocated from them are not paid twice.
BULK_STAGES = {"Production-China Stock", "In Stock China Warehouse"}
# By these stages a pre-shipment payment has necessarily been made.
SHIPPED_STAGES = {"On Its Way", "Dispatched"}
# The team requests a deposit about this many days after the PO is approved
# (median 5-6 days in the payment workbook). A deposit on an approved PO older
# than DEPOSIT_ASSUME_DAYS is taken as paid unless someone records otherwise.
DEPOSIT_LAG_DAYS = 6
DEPOSIT_ASSUME_DAYS = 21
# Below this share of recent POs with a deposit, a supplier is treated as
# "full payment" by default (UAT 6 Oct 2026: Kpower 33%, Great Century 0%).
DEPOSIT_RATE_MIN = 0.5
# Payment history whose dates scatter more than this (median absolute deviation,
# days) says nothing reliable about timing: the master-data / default rule is
# used instead (27 Oct 2026: Rizhao Pioneer +-22.5 days put three balances in
# that day's run; every other supplier is within 7).
TIMING_MAD_MAX = 10
# A request date someone planned (in the app or the team's workbook) was set
# against the due date of that day. When the PO slips by more than a week -
# its ETA moved in Cin7 or the forwarder report - the plan moves with it
# (UAT 16 Oct 2026: PO-135508 / PO-119793 kept 20 Oct after their ETA moved
# four weeks; the team moved them to 17 Nov). Only a slip moves a plan: a PO
# that comes forward is flagged, as Accounts may already have scheduled it
# (PO-131113, 26 Oct). A deposit or in-advance payment follows the PI, not the
# ship dates: its PO date moves when a draft is approved (VOG PO-140079).
REPLAN_MIN_DAYS = 7
# Cin7's ETA may sit this many days off the ETA a note set without having moved
# (16 Nov 2026: "ETA 29 Nov, without buffer" was typed into Cin7 as 2 Dec).
NOTE_ETA_SLACK_DAYS = 3
# A paid bulk-order deposit older than this is no longer chased onto shipment POs.
BULK_WAIT_DAYS = 180


def _d(s) -> dt.date | None:
    if not s:
        return None
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _s(d: dt.date | None) -> str | None:
    return d.isoformat() if d else None


def forwarder_dates(po: dict) -> dict:
    """ETA to port, ETD and Cin7's own ETA for a cached PO.

    From 17 Nov 2026 the forwarder's ETA and the ETD come from the Order
    Department's Cin7 notes, read at every refresh (update_cache.notes_eta), so
    they match the latest note. If Cin7's ETA has moved since that note, the
    forwarder ETA moves with it. Until a PO's notes have been read once, the
    Shipment Schedule's reading is used (it re-reads the notes Mon + Thu 14:00),
    moved by any later change in Cin7's own ETA. That bridge assumes the buffer
    stays the same: on 16 Nov the Order Department changed buffers, and the
    Monday refresh showed four wrong ETAs (Idelyn, 17 Nov)."""
    ship = po.get("ship") or {}
    eta_cin7 = _d(po.get("eta_cin7")) or _d(ship.get("eta"))
    note = po.get("notes_eta")
    if note is not None:
        port, set_eta = _d(note.get("eta_port")), _d(note.get("eta"))
        base = _d(note.get("cin7_base"))
        shifted = 0
        # Cin7's ETA moved after the app read the last note: from 26 Nov 2026 the
        # ETA is kept in Retail Pro, which writes the date to Cin7 but no note.
        # Follow Cin7 by the move. `cin7_base` is Cin7's ETA when the note was
        # read (update_cache.cin7_base), so a PO whose Cin7 ETA has never matched
        # its note is not "moved" (PO-137126: note ETA 21 Dec, Cin7 14 Dec since
        # September). Within NOTE_ETA_SLACK_DAYS of the note is not a move either:
        # "ETA 29 Nov 2026, without buffer" went into Cin7 as 2 Dec (PO-133628).
        if port and set_eta and eta_cin7 and base and abs((eta_cin7 - base).days) > 1                 and abs((eta_cin7 - set_eta).days) > NOTE_ETA_SLACK_DAYS:
            shifted = (eta_cin7 - base).days
            port = port + (eta_cin7 - base)
        return {"eta_port": port, "etd": _d(note.get("etd")), "eta_cin7": eta_cin7,
                "shifted": shifted, "note_stamp": note.get("stamp"), "source": "notes"}
    eta_port = _d(ship.get("eta_shipper"))
    shifted = 0
    ship_cin7 = _d(ship.get("eta"))
    # One day is ignored: the two apps round Cin7's UTC timestamps differently.
    if eta_port and eta_cin7 and ship_cin7 and abs((eta_cin7 - ship_cin7).days) > 1:
        shifted = (eta_cin7 - ship_cin7).days
        eta_port = eta_port + (eta_cin7 - ship_cin7)
    return {"eta_port": eta_port, "etd": _d(ship.get("etd")), "eta_cin7": eta_cin7,
            "shifted": shifted, "note_stamp": None, "source": "shipment"}


def by_supplier(table: dict):
    """Look a supplier up in a table keyed by supplier name (special
    arrangements): the exact name first, else the same word match
    the terms book uses.

    From 27 Nov 2026 Retail Pro raises POs in Cin7 under the suppliers' full
    legal names: PO-YAG6663 is "Watson Gym Equipment Ltd", so Watson's GBP
    arrangement keyed "Watson Gym Equipment" missed it and the lines came out in
    USD (Arlene / Idelyn, 1 Dec)."""
    keyed = {M._key(k): v for k, v in table.items()}
    book = T.TermsBook([{"supplier_name": k} for k in table])

    def get(*names):
        names = [n for n in names if n]
        for n in names:
            if M._key(n) in keyed:
                return keyed[M._key(n)]
        for n in names:
            row = book.match(n)
            if row:
                return keyed[M._key(row["supplier_name"])]
        return None
    return get


def supplier_namer(rp_suppliers: list[dict]):
    """One name per supplier: Retail Pro's (Rizqi, 1 Dec 2026: "standardize
    using one name as per Retail Pro").

    Since the 27 Nov cutover Retail Pro raises the Cin7 POs, under its supplier
    names ("Xiamen K-Power Trading Co Ltd"); the older POs and the team's typed
    entries carry Cin7's ("Kpower"), so the register listed each supplier twice.
    An older spelling is matched to Retail Pro's name or short name: the same
    name ignoring case, spaces and punctuation, or the terms book's word match
    when every distinctive word of it belongs to that supplier ("Iron Master
    Commercial in Stock" is not Iron Master's factory). Anything else - the
    forwarders, a supplier Retail Pro does not have - keeps its own name.
    -> name(str) -> (Retail Pro name or the name itself, Retail Pro short name or "")"""
    exact, words, short, rows = {}, {}, {}, []
    compact = lambda v: re.sub(r"[^a-z0-9]", "", str(v or "").lower())  # noqa: E731
    for sp in rp_suppliers or []:
        canon = M._norm(sp.get("name"))
        if not canon:
            continue
        short[canon] = M._norm(sp.get("preferred_name"))
        words[canon] = set()
        for alias in (canon, short[canon]):
            if alias:
                exact[M._key(alias)] = exact[compact(alias)] = canon
                words[canon] |= set(T._tokens(alias))
                rows.append({"supplier_name": alias, "rp": canon})
    book = T.TermsBook(rows)
    memo: dict[str, tuple[str, str]] = {}

    def name(v):
        v = M._norm(v)
        if v not in memo:
            canon = exact.get(M._key(v)) or exact.get(compact(v))
            if not canon and v:
                row = book.match(v)
                if row and set(T._tokens(v)) <= words[row["rp"]]:
                    canon = row["rp"]
            memo[v] = (canon, short[canon]) if canon else (v, "")
        return memo[v]
    return name


def weekdays_for(currency: str | None, pay_weekdays: dict | None = None) -> tuple:
    table = pay_weekdays or PAY_WEEKDAYS
    return tuple(table.get((currency or "USD").upper(), table.get("USD", DEFAULT_PAY_WEEKDAYS)))


def next_request_day(day: dt.date, weekdays: tuple = DEFAULT_PAY_WEEKDAYS) -> dt.date:
    """Today if today is a pay-run day, else the next one."""
    for i in range(7):
        c = day + dt.timedelta(days=i)
        if c.weekday() in weekdays:
            return c
    return day


def run_on_or_before(day: dt.date, weekdays: tuple = DEFAULT_PAY_WEEKDAYS) -> dt.date:
    """`day` if it is a pay-run day, else the last pay-run day before it."""
    for i in range(7):
        c = day - dt.timedelta(days=i)
        if c.weekday() in weekdays:
            return c
    return day


def request_day_for(due: dt.date, today: dt.date, weekdays: tuple = DEFAULT_PAY_WEEKDAYS) -> dt.date:
    """The last pay-run day on/before `due`, but never before the next one."""
    nxt = next_request_day(today, weekdays)
    for i in range(7):
        c = due - dt.timedelta(days=i)
        if c.weekday() in weekdays:
            return max(c, nxt)
    return nxt


def container_parts(raw: str) -> tuple[str, str]:
    """'FFAU1303365 (40HC) / TEMU0598351 (20GP)' -> ('40HC, 20GP', 'FFAU1303365, TEMU0598351')"""
    raw = raw or ""
    nums = re.findall(r"\b([A-Z]{4}\d{6,7})\b", raw.upper())
    sizes = re.findall(r"\b(20GP|40GP|40HC|40HQ|40NOR|40HICUBE|45HC|LCL)\b", raw.upper())
    return ", ".join(dict.fromkeys(sizes)), ", ".join(dict.fromkeys(nums))


def container_shares(rows: list[dict]) -> None:
    """The team's "%" column (Idelyn, 6 Nov 2026): each PO's share of the container it
    travels in, by PO value (USD) - 44% / 56% for two POs worth 7,421 and 9,295 - used
    to split a shared container's freight and AUD charges. Sets `cont_pct` (0-100) on
    every PO line with one container number; a PO split over several containers, a line
    added by hand and a PO without a USD value get none. Paid lines archived after Cin7
    received their PO still count, so the shares of a container add up to 100%.

    24 Nov 2026 (Idelyn, TRDU9243264): shares are to one decimal and a container's
    shares add up to exactly 100.0% - rounding each PO on its own showed 4.4 / 16.2 /
    6.1 / 32.9 / 40.4 as 4 + 16 + 6 + 33 + 40 = 99%."""
    value: dict[str, dict[str, float]] = {}
    for r in rows:
        nums = [n for n in (r.get("container_number") or "").split(", ") if n]
        if r.get("source") == "auto" and len(nums) == 1 and r.get("po_value_usd"):
            value.setdefault(nums[0], {})[r["po"]] = float(r["po_value_usd"])
    shares = {cont: shares_to_100(pos) for cont, pos in value.items()}
    for r in rows:
        r["cont_pct"] = None
        nums = [n for n in (r.get("container_number") or "").split(", ") if n]
        if r.get("source") != "auto" or len(nums) != 1:
            continue
        r["cont_pct"] = (shares.get(nums[0]) or {}).get(r.get("po"))


def shares_to_100(values: dict[str, float]) -> dict[str, float]:
    """Each key's share of the total in % to one decimal, adding up to exactly 100.0:
    every share is rounded down to a tenth and the tenths left over go to the shares
    that lost the most (largest remainder; a tie goes to the larger value). Empty when
    the total is not positive."""
    total = sum(values.values())
    if total <= 0:
        return {}
    exact = {k: v / total * 1000 for k, v in values.items()}         # in tenths of a %
    tenths = {k: int((x + 1e-9) // 1) for k, x in exact.items()}
    left = 1000 - sum(tenths.values())
    for k in sorted(exact, key=lambda k: (tenths[k] - exact[k], -values[k], k))[:left]:
        tenths[k] += 1
    return {k: t / 10 for k, t in tenths.items()}


# Who is paid. Rizqi (UAT): keep factory invoices apart from forwarder /
# customs broker invoices (Mainfreight, Ice Cargo).
FORWARDER_TYPES = {"Freight Payment", "Customs Brokerage", "GST Payment", "Government Duty",
                   "Cartage", "Local Cartage Delivery", "Detention Charges", "Document Charge",
                   "Handling Charge"}


def payee_of(row: dict) -> str:
    if row.get("source") == "auto" or row.get("pay_type") == "Supplier Payment":
        return "Supplier"
    return "Forwarder" if row.get("pay_type") in FORWARDER_TYPES else "Other"


def po_list(text: str) -> list[str]:
    """'PO 128830 - Impulse / PO-127734' -> ['PO-128830', 'PO-127734']"""
    return [f"PO-{n}" for n in dict.fromkeys(re.findall(r"(?<!\d)(\d{5,6})(?!\d)", text or ""))]


# ------------------------------------------------------------------ auto lines
def _calibrated(rule: dict, cal: dict | None) -> dict:
    """Apply what the team's own payment history says to the master-data rule.
    Percentages stay from master-data; whether a deposit is used, and when the
    balance is requested, follow practice where there is enough history."""
    if not cal:
        return rule
    rule = dict(rule)
    notes = []
    rate = cal.get("deposit_rate")
    if rate is not None and rate < DEPOSIT_RATE_MIN and rule["deposit_pct"]:
        notes.append(f"no deposit by default - only {rate:.0%} of {cal.get('deposit_pos')} recent POs had one")
        rule["deposit_pct"] = 0.0
    elif rate is not None and rate >= DEPOSIT_RATE_MIN and not rule["deposit_pct"] and cal.get("deposit_pct"):
        rule["deposit_pct"] = float(cal["deposit_pct"])
        notes.append(f"{cal['deposit_pct']:g}% deposit - taken on {rate:.0%} of {cal.get('deposit_pos')} recent POs")
    # Paid in advance on the PO date: there is no shipping date to measure the
    # team's habit against, so history does not move it.
    if cal.get("anchor") and cal.get("n", 0) >= 5 and rule["balance_anchor"] != "order":
        if (cal.get("mad") or 0) <= TIMING_MAD_MAX:
            off = int(cal["offset_days"])
            where = "ETD" if cal["anchor"] == "etd" else "forwarder ETA"
            rule["balance_anchor"], rule["balance_offset"] = cal["anchor"], off
            notes.append(f"requested {abs(off)} days {'before' if off <= 0 else 'after'} {where} "
                         f"(team history, {cal['n']} payments)")
        else:
            off = rule["balance_offset"]
            where = {"etd": "ETD", "eta": "forwarder ETA"}.get(rule["balance_anchor"], "the PO date")
            notes.append(f"requested {abs(off)} days {'before' if off <= 0 else 'after'} {where} "
                         f"({'master-data terms' if rule['source'] != 'default' else 'default'}: the team's "
                         f"payment dates scatter too widely to follow, +-{cal['mad']:g} days)")
    if notes:
        dep = rule["deposit_pct"]
        head = f"{dep:g}% deposit after approval; {100 - dep:g}% balance" if dep else "100%"
        rule["rule"] = f"{head} - " + "; ".join(notes)
        rule["source"] = f"{rule['source']} + team history"
    return rule


def _evidence(st: dict) -> bool:
    """A record that proves this payment line exists as recorded."""
    return bool(st.get("status") in ("Paid", "Requested") or st.get("paid_date")
                or st.get("paid_amount") is not None or st.get("amount") is not None
                or st.get("invoice_no") or st.get("request_date"))


def deposit_pct_of(pay_type) -> float | None:
    """'Deposit 30%' -> 30.0; 0.0 for a deposit with no percentage; None if the
    payment type is not a deposit at all ('Full payment less bulk deposit' is not)."""
    text = str(pay_type or "")
    if not text.strip().lower().startswith("deposit"):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    pct = float(m.group(1)) if m else 0.0
    return pct if 0 < pct < 100 else 0.0


def check_point_note(po: dict, points: list | None) -> str:
    """CHECK note for a PO whose Cin7 lines carry a SKU with an agreed credit on
    its PI (overrides 'check_points'): Iron Master's PRO90-V2 tooling cost comes
    back at USD 5.26 a unit on the first 3,000 units (Phoenix, 13 Nov 2026).
    Units are not counted across POs: received POs leave the Cin7 cache."""
    out = []
    for cp in points or []:
        sku = str(cp.get("sku") or "").strip().lower()
        if not sku or (cp.get("supplier") and M._key(cp["supplier"]) != M._key(po.get("supplier") or "")):
            continue
        units = sum(float(ln[2] or 0) for ln in po.get("lines") or []
                    if str(ln[0] or "").strip().lower() == sku)
        if units <= 0:
            continue
        per = float(cp.get("credit_usd_per_unit") or 0)
        out.append(f"{cp.get('label') or cp['sku']}: this PO has {units:g} x {cp['sku']}, so its PI should "
                   f"deduct USD {per:,.2f} x {units:g} = USD {per * units:,.2f}. {cp.get('rule') or ''}".strip())
    return " | ".join(out)


def auto_lines(cache: dict, terms_rows: list[dict], overrides: dict,
               calibration: dict | None = None, states: dict | None = None) -> tuple[list[dict], dict]:
    book = T.TermsBook(terms_rows, overrides.get("term_aliases"))
    cal_by = {k: v for k, v in ((calibration or {}).get("suppliers") or {}).items()}
    # Per PO, what people already recorded decides the split: a recorded
    # deposit/balance keeps two lines, a recorded full payment keeps one.
    recorded: dict[str, set] = {}
    for lid, st in (states or {}).items():
        po_ref, _, kind = lid.partition("|")
        # A deposit line someone typed as "Deposit x%" (relabelling a full
        # payment - Healthland, UAT 16 Oct) is a deposit even with nothing else on it.
        if not _evidence(st) and not (kind == "deposit" and deposit_pct_of(st.get("pay_type")) is not None):
            continue          # e.g. only the "Final" box ticked: says nothing about the split
        recorded.setdefault(po_ref, set()).add(kind)
    special = by_supplier(overrides.get("special_arrangements") or {})
    transit = overrides.get("transit_weeks") or {}
    lines: list[dict] = []
    stats = {"open_pos": 0, "bulk_excluded": 0, "no_terms": set(), "no_eta": 0,
             "awaiting_approval": 0, "calibrated": 0}

    # Suppliers whose BULK order takes the deposit (K-Life). Their shipment POs
    # are paid in one payment; when the bulk order is closed its deposit is
    # reallocated to a shipment PO, which then pays the rest (Rizqi, 27 Oct:
    # PO-135014 voided, deposit moved to PO-142641). Kpower / Iron Master /
    # Bodylonger / Imbell bulk orders need no payment, so their China-stock POs
    # stay out of the list.
    bulk_dep = {M._key(x) for x in overrides.get("bulk_deposit_suppliers") or []}
    bulk_dep_book = T.TermsBook([{"supplier_name": x} for x in overrides.get("bulk_deposit_suppliers") or []])
    is_bulk_dep = lambda name: M._key(name) in bulk_dep or bool(bulk_dep_book.match(name))  # noqa: E731
    stats["bulk_included"] = 0

    for ref, po in sorted(cache.get("pos", {}).items()):
        if not po.get("is_open"):
            continue
        bulk = po.get("stage_raw") in BULK_STAGES
        if bulk and not is_bulk_dep(po["supplier"]):
            stats["bulk_excluded"] += 1
            continue
        if bulk:
            stats["bulk_included"] += 1
        stats["open_pos"] += 1
        ship = po.get("ship") or {}
        trow = book.match(po["supplier"])
        sp = special((trow or {}).get("supplier_name"), po["supplier"])
        rule = T.parse_terms(trow, sp)
        if not sp:
            cal = cal_by.get(M._key(po["supplier"]))
            if cal:
                rule = _calibrated(rule, cal)
                stats["calibrated"] += 1
        if not trow and not sp:
            stats["no_terms"].add(po["supplier"])
        # Unapproved New POs are drafts in Cin7: nothing is requested on them.
        # (A bulk-order deposit is requested before Cin7 approval - the team
        # paid K-Life PO-135014's deposit while it was unapproved.)
        awaiting = po.get("stage_raw") in ("New", "NEW") and not po.get("is_approved") and not bulk
        if awaiting:
            stats["awaiting_approval"] += 1

        # Forwarder ETA / ETD from the Order Department's Cin7 notes, read at
        # this refresh (Monday's ETA updates are mostly in before 13:00).
        fd = forwarder_dates(po)
        eta_port, eta_cin7, eta_shifted = fd["eta_port"], fd["eta_cin7"], fd["shifted"]
        eta_used = eta_port or eta_cin7
        etd = fd["etd"]
        etd_est = False
        if not etd and eta_used:
            weeks = transit.get(po.get("state") or "", 5)
            etd, etd_est = eta_used - dt.timedelta(weeks=weeks), True
        anchors = {"order": _d(po.get("po_date")), "etd": etd, "eta": eta_used}
        if not eta_used:
            stats["no_eta"] += 1

        flags = []
        if rule["source"] == "default":
            flags.append("payment terms not in master-data")
        if not po.get("usd_exact"):
            flags.append(f"USD {po.get('usd_source')}")
        if not eta_port and eta_cin7:
            flags.append("no forwarder ETA - Cin7 ETA used")
        if eta_shifted and fd["source"] == "notes":
            flags.append(f"forwarder ETA moved {eta_shifted:+d} days with Cin7's ETA, "
                         "which changed after the last ETA note")
        elif eta_shifted:
            flags.append(f"forwarder ETA moved {eta_shifted:+d} days with Cin7's ETA "
                         "(Cin7 notes not read yet)")
        if etd_est and rule["balance_anchor"] == "etd":
            flags.append(f"ETD estimated (ETA - {transit.get(po.get('state') or '', 5)} wks)")
        if po.get("unmapped_skus"):
            flags.append(f"{len(po['unmapped_skus'])} SKU(s) not in master")
        review = ""
        if bulk:
            review = ("Bulk order deposit - when the bulk order is closed, record its deposit on the "
                      "shipment PO it is reallocated to")
            flags.append(review)
        # A credit agreed on the PI (PRO90-V2 tooling): CHECK on every payment
        # line of the PO, since whichever payment is next must come off the PI.
        check = "" if bulk else check_point_note(po, overrides.get("check_points"))
        if check:
            flags.append(check)

        base = {
            "source": "auto",
            "po": ref,
            "po_list": [ref],
            "cin7_id": po.get("cin7_id"),
            "vendor": po["supplier"],
            "terms_supplier": (trow or {}).get("supplier_name"),
            # A bulk order is not stock for any one state until it is allocated.
            "branch": "Bulk" if bulk else po.get("branch"),
            "state": "" if bulk else (po.get("state") or ""),
            "segment": po.get("segment") or "Retail",
            "segment_mixed": po.get("segment_mixed"),
            "stage": "Bulk (China stock)" if bulk else po.get("stage"),
            "stage_raw": po.get("stage_raw"),
            "bulk": bulk,
            # A shipment PO of a bulk-deposit supplier (K-Life): one payment, less
            # a bulk order's deposit if it was moved to this PO.
            "bulk_dep_supplier": bool(not bulk and is_bulk_dep(po["supplier"])),
            "entry_date": po.get("po_date"),
            "supplier_invoice": po.get("supplier_invoice"),
            "etd": _s(etd), "etd_estimated": etd_est,
            "eta_port": _s(eta_port), "eta_cin7": _s(eta_cin7),
            "eta_note": fd["note_stamp"],
            "container": ship.get("container_raw") or po.get("container_cin7") or "",
            "forwarder": ship.get("forwarder") or "",
            "delay_days": ship.get("delay_days"),
            "po_value_usd": po.get("value_usd"),
            "po_value_aud": po.get("value_aud"),
            "usd_exact": po.get("usd_exact"),
            "terms_text": rule.get("terms_text"),
            "terms_rule": rule["rule"],
            "terms_source": rule["source"],
            "flags": flags,
        }
        usd = float(po.get("value_usd") or 0)
        dep = float(rule["deposit_pct"] or 0)
        rec = recorded.get(ref, set())
        if "deposit" in rec:
            # A deposit was recorded on this PO: it keeps two lines whatever the
            # supplier's default, and a stale "full" record from an earlier sync
            # does not undo that. A balance alone proves nothing - the 25 Sep
            # seed filed plain "For Payment" rows under "balance".
            typed = deposit_pct_of(((states or {}).get(f"{ref}|deposit") or {}).get("pay_type"))
            if typed or not dep:
                dep = float(typed or T.parse_terms(trow, sp)["deposit_pct"]
                            or (cal_by.get(M._key(po["supplier"])) or {}).get("deposit_pct") or 30)
                base["terms_rule"] = (f"{dep:g}% deposit recorded for this PO; {100 - dep:g}% balance"
                                      + (" - " + rule["rule"].split(" - ", 1)[1] if " - " in rule["rule"] else ""))
        elif "full" in rec:
            if dep:
                base["terms_rule"] = "100% - recorded as one payment for this PO"
            dep = 0.0
        elif not bulk and is_bulk_dep(po["supplier"]):
            # K-Life shipment PO: the deposit was paid on the bulk order, so this
            # PO is one payment (less the bulk deposit, on the PO it is moved to).
            base["terms_rule"] = ("100% one payment - the deposit is paid on the bulk (China stock) order; "
                                  "the shipment PO it is reallocated to pays the rest"
                                  + (" - " + rule["rule"].split(" - ", 1)[1] if " - " in rule["rule"] else ""))
            dep = 0.0
        mile = []
        if bulk:
            # Only the deposit is paid on the bulk order; balances follow on
            # the shipment POs it is allocated to.
            dep = dep or float(T.parse_terms(trow, sp)["deposit_pct"] or 30)
            mile.append(("deposit", f"Bulk deposit {dep:g}%", dep, "order", DEPOSIT_LAG_DAYS))
        elif dep:
            mile.append(("deposit", f"Deposit {dep:g}%", dep, "order", DEPOSIT_LAG_DAYS))
            mile.append(("balance", f"Balance {100 - dep:g}%", 100 - dep,
                         rule["balance_anchor"], rule["balance_offset"]))
        if not bulk and not dep:
            mile.append(("full", "Full payment 100%", 100.0,
                         rule["balance_anchor"], rule["balance_offset"]))
        for kind, label, pct, anchor, offset in mile:
            a = anchors.get(anchor)
            due = a + dt.timedelta(days=offset) if a else None
            # What must already have been paid, given how far the PO has got.
            assumed = None
            po_age = (dt.date.today() - anchors["order"]).days if anchors["order"] else 999
            if kind == "deposit" and not bulk and po.get("past_deposit_stage") and (
                    po.get("stage_raw") in SHIPPED_STAGES or po_age > DEPOSIT_ASSUME_DAYS):
                assumed = f"deposit assumed paid - PO is {po.get('stage')}, raised {po_age} days ago"
            elif (po.get("stage_raw") in SHIPPED_STAGES and
                  (anchor == "order" or (anchor == "etd" and offset < 0))):
                assumed = f"pre-shipment payment assumed paid - PO is {po.get('stage')}"
            est = round(usd * pct / 100.0, 2)
            # A supplier invoicing in another currency (Watson: GBP) gets lines
            # in that currency; Cin7 only has USD costs, so the amount comes
            # from the PI (Idelyn, 31 Oct).
            cur = str((sp or {}).get("currency") or "USD").upper()
            lines.append({
                **base,
                "line_id": f"{ref}|{kind}",
                "kind": kind,
                "pay_type": label,
                "pct": pct,
                "currency": cur,
                "amount_auto": est if cur == "USD" else 0.0,
                **({} if cur == "USD" else {"flags": [
                    *flags, f"{po['supplier']} invoices in {cur}: enter the {cur} amount from the PI "
                            f"(Cin7's cost estimate is USD {est:,.2f})"]}),
                "due_auto": _s(due),
                "due_anchor": anchor,
                "assumed_paid": assumed,
                "awaiting_approval": awaiting,
                "review": review if (kind == "deposit" or bulk) else "",
                "check_point": check,
            })
    stats["no_terms"] = sorted(stats["no_terms"])
    return lines, stats



# ----------------------------------------------------------------------- merge
def _po_context(auto: list[dict]) -> dict[str, dict]:
    ctx = {}
    for ln in auto:
        ctx.setdefault(ln["po"], ln)
    return ctx


def _bulk_deposits(auto: list[dict], states: dict, today: dt.date) -> tuple[dict, dict]:
    """K-Life: deposits paid (or requested) on bulk orders - open, or since closed
    or voided - and what is still waiting to be moved to a shipment PO. There is
    no long-term deposit with K-Life: each one goes to a shipment PO, chosen by
    hand (Rizqi, 28 Oct 2026).
    -> ({bulk PO: {key, amount, when}}, {bulk PO: {key, left}})"""
    paid = {}
    for ln in auto:
        if not (ln.get("bulk") and ln["kind"] == "deposit"):
            continue
        st = states.get(ln["line_id"]) or {}
        if not (st.get("status") in ("Paid", "Requested") or st.get("paid_date")):
            continue
        v = st.get("paid_amount") if st.get("paid_amount") is not None else st.get("amount")
        paid[ln["po"]] = {"key": M._key(ln["vendor"]), "amount": float(v if v is not None else ln["amount_auto"] or 0),
                          "when": _d(st.get("paid_date") or st.get("request_date"))}
    used: dict[str, float] = {}
    for st in states.values():
        ref = st.get("bulk_from")
        if ref:
            amt = st.get("bulk_amount") if st.get("bulk_amount") is not None else (paid.get(ref) or {}).get("amount")
            used[ref] = used.get(ref, 0.0) + float(amt or 0)
    waiting = {}
    for ref, b in paid.items():
        left = round(b["amount"] - used.get(ref, 0.0), 2)
        if left > 0.01 and (not b["when"] or (today - b["when"]).days <= BULK_WAIT_DAYS):
            waiting[ref] = {"key": b["key"], "left": left}
    return paid, waiting


def _less_bulk_deposit(row: dict, st: dict, auto_amt: float, bulk_paid: dict, waiting: dict) -> float:
    """A K-Life shipment PO's one payment: less the bulk deposit someone moved to
    it; flagged while a paid bulk deposit has not been moved to any PO yet."""
    ref = st.get("bulk_from")
    row["bulk_from"], row["bulk_amount_stored"] = ref, st.get("bulk_amount")
    if ref:
        amt = st.get("bulk_amount") if st.get("bulk_amount") is not None else (bulk_paid.get(ref) or {}).get("amount")
        if amt is None:
            row["flags"] = [*row["flags"], f"no paid deposit on record for bulk order {ref} - enter the amount moved"]
            return auto_amt
        row["bulk_deposit"] = float(amt)
        row["amount_basis"] = f"PO value less the deposit paid on bulk order {ref}"
        row["flags"] = [*row["flags"], f"less USD {float(amt):,.2f} deposit paid on bulk order {ref}"]
        return round(max(0.0, float(row.get("po_value_usd") or 0) - float(amt)), 2)
    if st.get("status") in ("Paid", "Requested", "Not Payable"):
        return auto_amt
    pend = [(r, w["left"]) for r, w in sorted(waiting.items()) if w["key"] == M._key(row.get("vendor") or "")]
    if pend:
        txt = ("; ".join(f"USD {left:,.2f} deposit paid on bulk order {r}" for r, left in pend)
               + " is not allocated to a shipment PO yet - if it was moved to this PO, enter it under "
                 "Bulk deposit reallocated from (✎)")
        row["review"] = txt
        row["flags"] = [*row["flags"], txt]
    return auto_amt


def _paid_fields(row: dict, st: dict) -> None:
    """Accounts' paid currency and the AUD a payment cost. Once a paid amount is
    in, the currency defaults to the line's own; paid in AUD, the AUD is the
    paid amount itself. Anything Accounts types wins."""
    paid = st.get("paid_amount")
    cur = st.get("paid_currency") or (row.get("currency") if paid is not None else None)
    aud = st.get("paid_amount_aud")
    if aud is None and cur == "AUD" and paid is not None:
        aud = paid
    row.update(paid_currency=cur, paid_amount_aud=aud,
               paid_currency_default=bool(cur and not st.get("paid_currency")),
               paid_aud_default=bool(aud is not None and st.get("paid_amount_aud") is None))


def replanned(row: dict, st: dict, due: dt.date | None, today: dt.date,
              pay_weekdays: dict | None = None) -> dict:
    """The record with its planned request date moved later by as much as the due
    date has slipped since the plan was made (`plan_due`), if that is more than
    a week. A line already sent to Accounts, paid or written off keeps its date,
    and so does a payment anchored on the PO date (deposit, paid in advance).
    A paid date counts as paid even when the stored status is empty: Accounts
    often types only the paid date (12 Nov: PO-137130 paid 3 Nov showed under
    17 Nov; PO-139260/135506/137127 paid 10 Nov showed under 24 Nov)."""
    req, base = _d(st.get("request_date")), _d(st.get("plan_due"))
    if not (req and base and due) or row.get("due_anchor") == "order" \
            or st.get("status") in ("Requested", "Paid", "Not Payable") or st.get("paid_date"):
        return st
    shift = (due - base).days
    etd = _d(row.get("etd"))
    if shift > REPLAN_MIN_DAYS and etd and not row.get("etd_estimated") and req <= etd:
        # Not shipped yet, and planned for before it ships: a later arrival
        # does not delay a payment made before shipment (2 Nov: Imbell PO-130210,
        # planned 3 Nov, ETD 3 Nov, forwarder ETA moved 13 days later).
        return st
    if shift < -REPLAN_MIN_DAYS:
        row["flags"] = [*(row.get("flags") or []),
                        f"the due date moved {-shift} days earlier after the request date was "
                        f"planned ({req:%d/%m}) - check whether to request it sooner"]
        return st
    if shift <= REPLAN_MIN_DAYS:
        return st
    # Move by the slip, but never past the pay run for the new due date - a plan
    # already later than the old due date would otherwise land after it (bug
    # check 28 Oct: Crossmax balances planned 3 Nov went to 10 / 17 Nov, past
    # their new due dates and ETDs) - and never earlier than planned.
    wd = weekdays_for(row.get("currency"), pay_weekdays)
    new = max(req, min(request_day_for(req + dt.timedelta(days=shift), today, wd),
                       request_day_for(due, today, wd)))
    if new == req:
        return st
    row["replanned_from"] = _s(req)
    row["flags"] = [*(row.get("flags") or []),
                    f"request date moved from {req:%d/%m} to {new:%d/%m}: the due date moved "
                    f"{shift:+d} days after the request date was planned"]
    return {**st, "request_date": _s(new)}


def merge(auto: list[dict], states: dict[str, dict], manual: list[dict],
          today: dt.date, forecast_weeks: int = 4, po_index: dict | None = None,
          branch_state: dict | None = None,
          branch_name: dict | None = None,
          pay_weekdays: dict | None = None) -> tuple[list[dict], dict]:
    nxt = next_request_day(today, weekdays_for("USD", pay_weekdays))
    nxt_aud = next_request_day(today, weekdays_for("AUD", pay_weekdays))
    horizon = nxt + dt.timedelta(weeks=forecast_weeks)
    out: list[dict] = []

    def finish(row: dict, due: dt.date | None, st: dict) -> dict:
        wd = weekdays_for(row.get("currency"), pay_weekdays)
        nxt_l = next_request_day(today, wd)       # this line's next pay run
        req = _d(st.get("request_date"))
        status = st.get("status")
        if st.get("paid_date") and status != "Not Payable":
            # A paid date is a payment, whatever the status cell still says
            # (Accounts, 29 Oct: 23 lines paid 27 Oct were left "For Payment"
            # and moved to the 3 Nov run).
            status = "Paid"
        if not status and row.get("awaiting_approval"):
            if req is None:
                status = "Awaiting Approval"
            else:
                # Scheduled by hand on a draft PO: Great Century's PI is paid in
                # advance and the PO approved in Cin7 when it is paid (UAT 16 Oct).
                row["flags"] = [*(row.get("flags") or []),
                                "draft PO in Cin7 (not approved yet) - in the pay run because a "
                                "request date was set; approve it when paying"]
        if not status:
            if row.get("assumed_paid"):
                status = "Paid"
                row["status_assumed"] = True
            elif req is not None:
                status = "For Payment" if req <= nxt_l else "Forecast"
            elif due is None:
                status = "Date TBC"
            else:
                status = "For Payment" if request_day_for(due, today, wd) <= nxt_l else "Forecast"
        request_from_paid = False
        if req is None and status == "Paid" and _d(st.get("paid_date")):
            # Paid before anyone saved a request date: the run the app planned showed
            # only while the line was unpaid, so it dropped out of its run once Accounts
            # logged the payment (16 Nov, Idelyn: PO-144008 deposit planned for and paid
            # 10 Nov; PO-141337 balance paid early on 10 Nov). It belongs to the pay run
            # on or before its paid date.
            req = run_on_or_before(_d(st.get("paid_date")), wd)
            request_from_paid = True
        if req is None and status not in ("Paid", "Not Payable", "Date TBC", "Awaiting Approval"):
            req = request_day_for(due, today, wd) if due else nxt_l
        carried = None
        if status == "For Payment" and req is not None and req < today:
            # Planned for a date that has passed and still not paid: it goes
            # in the next run (UAT: three POs still showed 6 Oct on 9 Oct).
            # A date still to come stays as typed even when it is not a pay-run
            # day: Accounts also pay between runs (16 Dec, Elrina: PO-137233 USD
            # set to Thu 17 Dec kept showing Tue 22 Dec).
            carried, req = req, nxt_l
        if row.get("check_point") and status not in ("Requested", "Paid", "Not Payable"):
            # Purple CHECK until the line goes to Accounts; the note stays in Checks.
            row["review"] = " | ".join(x for x in (row.get("review"), row["check_point"]) if x)
        stored_final = st.get("finalised")
        if stored_final is None:
            # Default: confirmed once someone has entered the PI amount or invoice.
            final = bool(row.get("source") == "manual" or row.get("amount_overridden")
                         or row.get("invoice_no"))
        else:
            final = bool(stored_final)
        row.update({
            "finalised": final,
            "finalised_stored": stored_final,
            "payee": payee_of(row),
            "status_stored": st.get("status") or "",
            "request_stored": st.get("request_date") or "",
            "request_from_paid": request_from_paid,
            "not_final": bool(not final and status not in ("Paid", "Not Payable", "Awaiting Approval")),
            "status": status,
            "due_date": _s(due),
            "request_date": _s(req),
            "paid_date": st.get("paid_date"),
            "comment": st.get("comment") or "",
            "updated_by": st.get("updated_by"),
            "updated_at": st.get("updated_at"),
            "overdue": bool(due and due < today and status in ("For Payment", "Requested", "On Hold")),
            "next_run": _s(nxt_l),
            "carried_from": _s(carried),
            "in_request": bool(status == "For Payment" and req and req <= nxt_l),
            # The whole batch for this line's next pay run: still to send + already sent.
            "this_request": bool((status == "For Payment" and req and req <= nxt_l)
                                 or (status == "Requested" and req and today <= req <= nxt_l)),
            "in_window": bool(status in ("For Payment", "Requested", "On Hold", "Forecast")
                              and req and req <= horizon),
        })
        return row

    # What was actually invoiced / paid as a deposit, per PO, so the balance is
    # the PO value less the real deposit rather than a fixed percentage of it.
    dep_actual = {}
    for ln in auto:
        if ln["kind"] == "deposit":
            st = states.get(ln["line_id"], {})
            v = st.get("paid_amount") if st.get("paid_amount") is not None else st.get("amount")
            if v is not None and (st.get("currency") or ln["currency"]) == "USD":
                dep_actual[ln["po"]] = float(v)
    bulk_paid, waiting = _bulk_deposits(auto, states, today)
    for ln in auto:
        st = states.get(ln["line_id"], {})
        if not st and ln["kind"] == "full" and f"{ln['po']}|deposit" not in states:
            # Recorded against the old "balance" line before this PO became a
            # single payment: it is the same payment, so it carries over.
            st = states.get(f"{ln['po']}|balance", {})
        row = dict(ln)
        row["currency"] = st.get("currency") or ln["currency"]
        auto_amt = ln["amount_auto"]
        if ln["kind"] == "balance" and ln["po"] in dep_actual and ln.get("po_value_usd"):
            auto_amt = round(max(0.0, float(ln["po_value_usd"]) - dep_actual[ln["po"]]), 2)
            row["amount_basis"] = "PO value less the deposit recorded"
        if ln.get("bulk_dep_supplier") and ln["kind"] == "full":
            auto_amt = _less_bulk_deposit(row, st, auto_amt, bulk_paid, waiting)
        row["amount"] = st["amount"] if st.get("amount") is not None else auto_amt
        row["amount_overridden"] = st.get("amount") is not None
        row["invoice_no"] = st.get("invoice_no") or ""
        row["pay_type"] = st.get("pay_type") or (
            "Full payment less bulk deposit" if row.get("bulk_deposit") else ln.get("pay_type", ""))
        row["pay_type_overridden"] = bool(st.get("pay_type"))
        row["supplier"] = ln.get("vendor", "")
        row["vendor_entity"] = st.get("vendor_entity") or ln.get("vendor", "")
        row["vendor"] = row["vendor_entity"]
        row["acc_scheduled_date"] = st.get("acc_scheduled_date")
        row["paid_amount"] = st.get("paid_amount")
        _paid_fields(row, st)
        due = _d(st.get("due_date")) or _d(ln["due_auto"])
        row["due_overridden"] = bool(st.get("due_date"))
        out.append(finish(row, due, replanned(row, st, due, today, pay_weekdays)))

    ctx = {**(po_index or {}), **_po_context(auto)}
    bstate = {M._key(k): v for k, v in (branch_state or {}).items()}
    bname = {M._key(k): v for k, v in (branch_name or {}).items()}
    for m in manual:
        pos = po_list(m.get("po_refs") or "")
        first = next((ctx[p] for p in pos if p in ctx), {})
        segs = {ctx[p].get("segment") for p in pos if p in ctx} - {None, ""}
        typed = m.get("branch") or ""
        tk = M._key(typed)
        tidy = bname.get(tk) or (next((v for k, v in sorted(bname.items())
                                      if len(tk) >= 5 and k.startswith(tk)), "") if tk else "")
        branch = tidy or typed or first.get("branch") or ""
        sups = [s for s in dict.fromkeys(ctx[p].get("supplier") or ctx[p].get("vendor") or "" for p in pos if p in ctx)
                if s]
        state = (m.get("state") or bstate.get(M._key(branch)) or first.get("state")
                 or next((v for k, v in bstate.items() if len(k) >= 5 and M._key(branch)
                          and k.startswith(M._key(branch))), ""))
        row = {
            "source": "manual",
            "line_id": f"M{m['id']}",
            "manual_id": m["id"],
            "kind": "charge",
            "po": m.get("po_refs") or "",
            "po_list": pos,
            "cin7_id": first.get("cin7_id"),
            "vendor": m.get("vendor") or first.get("forwarder") or "",
            "vendor_entity": m.get("vendor") or first.get("forwarder") or "",
            "pay_type": m.get("pay_type") or "Other",
            "branch": branch,
            "state": state,
            # A charge shared by Retail and Commercial POs is reported once,
            # under the segment given by hand or else its first PO.
            "segment": m.get("segment") or (first.get("segment") if segs else "") or "",
            "segment_mixed": len(segs) > 1,
            "stage": first.get("stage") or "",
            "entry_date": m.get("entry_date"),
            "etd": first.get("etd"), "eta_port": first.get("eta_port"),
            "eta_cin7": first.get("eta_cin7"), "container": first.get("container") or "",
            "forwarder": first.get("forwarder") or "",
            "terms_rule": "", "flags": [],
            "invoice_no": m.get("doc_no") or "",
            "supplier": ", ".join(sups),
            # Kept as a list too: names contain ", " themselves ("Xiamen K-Life
            # Sport Co., Ltd"), so the joined text cannot be split back (Rizqi, 30 Oct).
            "suppliers": sups,
            "acc_scheduled_date": m.get("acc_scheduled_date"),
            "paid_amount": m.get("paid_amount"),
            "pct": None,
            "currency": m.get("currency") or "AUD",
            "amount": m.get("amount") or 0.0,
            "created_by": m.get("created_by"),
        }
        _paid_fields(row, m)
        st = {"status": m.get("status"), "request_date": m.get("request_date"),
              "finalised": m.get("finalised"),
              "paid_date": m.get("paid_date"), "comment": m.get("comment"),
              "updated_by": m.get("updated_by") or m.get("created_by"),
              "updated_at": m.get("updated_at") or m.get("created_at")}
        due = _d(m.get("due_date"))
        if due is None and not st["status"]:
            st["status"] = "For Payment"          # no due date given: pay in the next run
            st["request_date"] = st["request_date"] or _s(
                next_request_day(today, weekdays_for(row["currency"], pay_weekdays)))
        out.append(finish(row, due, st))

    for r in out:
        r["container_size"], r["container_number"] = container_parts(r.get("container") or "")
    container_shares(out)
    out.sort(key=lambda r: (r.get("request_date") or "9999", r.get("due_date") or "9999",
                            r.get("vendor") or "", r.get("po") or ""))
    return out, {"today": _s(today), "next_request": _s(nxt), "next_request_aud": _s(nxt_aud),
                 "horizon": _s(horizon), "forecast_weeks": forecast_weeks}
