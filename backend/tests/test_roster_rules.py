"""Roster import + R2/R3/R4. Synthetic data only (real statements/rosters are never used in tests)."""
import io
import zipfile

import openpyxl

from tests.conftest import register_and_login, unique_email
from tests.test_governance_phase5 import _auth, _invite, _owner
from tests.test_policy_sync_and_r5_r6 import _second_tenant_header

HDR = ["", "Driver name", "UNIT #", "Team/Solo", "RATE", "Notes", "Last week end", "Start odometer", "End odometer", "RESULT", "Per mile charge", "Source"]


def _xlsx(rows, sheet="KF 11.23-11.29"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(["Payroll Summary"])
    ws.append([])
    ws.append([])
    ws.append(HDR)
    for r in rows:
        ws.append([""] + list(r))
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def _row(name, unit="UNIT 254", rate="$11/$1000", note=None, s=1000, e=2000):
    res = e - s
    cpm = float(rate.split("/")[0].strip("$")) / 100
    return [name, unit, "SOLO", rate, note, s, s, e, res, round(res * cpm, 2), "ELD"]


def _import(client, h, content, week="2026-11-23", carrier="KF", **kw):
    return client.post("/api/roster/import", headers=h, data={"carrier": carrier, "week_start": week, **kw},
                       files={"file": ("r.xlsx", content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})


def _stmt(stmt, name="TADEE BAHATI", lease=("$1,000.00",), miles=(1000, "0.11", "$110.00"), unit="254"):
    lines = "".join(f"Truck Lease                 11/23/2026   Truck Lease for UNIT {unit}   1   {a}   (${a.strip('$')})\n" for a in lease)
    if miles:
        q, rt, amt = miles
        lines += f"11 Cents Per Mile           12/6/2026    PER MILE CHARGE UNIT {unit}   {q:,}   ${rt}   ({amt})\n"
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt}   Driver: {name}   Unit Number: {unit}
Period Start: 11/23/2026   Period End: 11/29/2026
  Earnings:   $4,730.00   Pay to: K&F EXPRESS LLC
  Net Pay:   $3,000.00
Deductions
Description                 Date           Description        Quantity  Rate  Total amount
{lines}Powered by datatruck.io
"""


def _run(client, h, stmt, raw, driver="d1"):
    r = client.post("/api/files/parse-sections", headers=h, json={"statement_id": stmt, "raw_text": raw, "driver_id": driver, "gross": 4730.0, "run_audit": True})
    assert r.status_code == 200, r.text
    return [a for a in r.json()["alerts"] if a["ruleCode"].startswith(("R2_", "R3_", "R4_", "ROSTER_"))]


def test_clean_statement_matches_roster_no_findings(client):
    h = _owner(client)
    assert _import(client, h, _xlsx([_row("TADEE BAHATI")])).status_code == 200
    assert _run(client, h, "S-OK", _stmt("S-OK")) == []


def test_no_roster_means_checks_do_not_run(client):
    h = _owner(client)
    assert _run(client, h, "S-NR", _stmt("S-NR", lease=("$5.00",))) == []


def test_r4_wrong_lease_amount_and_missing_lease(client):
    h = _owner(client)
    _import(client, h, _xlsx([_row("TADEE BAHATI")]))
    a = _run(client, h, "S-W", _stmt("S-W", lease=("$900.00",)))
    assert [x["ruleCode"] for x in a] == ["R4_TRUCK_PAYMENT_PRORATION"] and a[0]["expectedValue"] == 1000.0 and a[0]["actualValue"] == 900.0
    b = _run(client, h, "S-M", _stmt("S-M", lease=()), driver="d2")
    assert [x["ruleCode"] for x in b] == ["R4_TRUCK_PAYMENT_PRORATION"] and b[0]["actualValue"] == 0.0


def test_r4_swap_pair_accepts_both_boundary_readings(client):
    # truck A until 11/25 (STOP) + truck B from 11/25 (START): 900 and 1000 split over 2+5 days (or 3+4).
    rows = [_row("TADEE BAHATI", unit="UNIT 111", rate="$11/$900", note="STOP 11/25"),
            _row("TADEE BAHATI", unit="UNIT 222", rate="$11/$1000", note="START 11/25")]
    h = _owner(client)
    _import(client, h, _xlsx(rows))
    ok = round(900 * 2 / 7 + 1000 * 5 / 7, 2)       # 2 + 5 days
    ok2 = round(900 * 3 / 7 + 1000 * 4 / 7, 2)      # 3 + 4 days
    for i, amt in enumerate((ok, ok2)):
        raw = _stmt(f"S-SW{i}", lease=(f"${amt}",), miles=None)
        a = [x for x in _run(client, h, f"S-SW{i}", raw, driver=f"s{i}") if x["ruleCode"] == "R4_TRUCK_PAYMENT_PRORATION"]
        assert a == [], (amt, a)
    bad = [x for x in _run(client, h, "S-SWB", _stmt("S-SWB", lease=("$1000.00",), miles=None), driver="s9") if x["ruleCode"] == "R4_TRUCK_PAYMENT_PRORATION"]
    assert len(bad) == 1


def test_r2_rate_mismatch_and_r3_miles_mismatch(client):
    h = _owner(client)
    _import(client, h, _xlsx([_row("TADEE BAHATI")]))
    r2 = _run(client, h, "S-R2", _stmt("S-R2", miles=(1000, "0.15", "$150.00")))
    assert "R2_PER_MILE_RATE_MISMATCH" in [x["ruleCode"] for x in r2]
    r3 = _run(client, h, "S-R3", _stmt("S-R3", miles=(1300, "0.11", "$143.00")), driver="d3")
    assert [x["ruleCode"] for x in r3] == ["R3_LEASE_MILES_VS_ODOMETER"]
    assert r3[0]["expectedValue"] == 110.0 and r3[0]["actualValue"] == 143.0


def test_free_text_note_lowers_r3_severity_and_unknown_driver_is_suggestion_only(client):
    h = _owner(client)
    _import(client, h, _xlsx([_row("TADEE BAHATI", note="500 less calculated")]))
    r3 = _run(client, h, "S-T", _stmt("S-T", miles=(1500, "0.11", "$165.00")))
    assert [x["ruleCode"] for x in r3] == ["R3_LEASE_MILES_VS_ODOMETER"] and r3[0]["severity"] == "LOW"
    nf = _run(client, h, "S-NF", _stmt("S-NF", name="SOMEONE ELSE"), driver="d9")
    assert [x["ruleCode"] for x in nf] == ["ROSTER_DRIVER_NOT_FOUND"]


def test_import_is_admin_only_tenant_scoped_and_revisioned(client):
    h = _owner(client)
    user = _invite(client, h, "USER")
    x = _xlsx([_row("TADEE BAHATI")])
    assert _import(client, user, x).status_code == 403
    r = _import(client, h, x)
    assert r.status_code == 200 and r.json()["revision"] == 1
    assert _import(client, h, x).status_code == 409                       # identical file
    r2 = _import(client, h, _xlsx([_row("TADEE BAHATI", e=2500)]))
    assert r2.json()["revision"] == 2
    ws = client.get("/api/roster", headers=h).json()
    assert len(ws) == 2 and client.get(f"/api/roster/{ws[0]['id']}", headers=h).json()["rows"][0]["driver"] == "TADEE BAHATI"
    # another tenant sees nothing and cannot read ids
    h2 = _second_tenant_header(client, h)
    assert client.get("/api/roster", headers=h2).json() == []
    assert client.get(f"/api/roster/{ws[0]['id']}", headers=h2).status_code == 404


def test_import_rejects_bad_input(client):
    h = _owner(client)
    assert _import(client, h, b"not a zip").status_code == 400
    assert _import(client, h, b"").status_code == 400
    assert _import(client, h, _xlsx([_row("A B")]), week="nope").status_code == 400
    assert _import(client, h, _xlsx([_row("A B")]), carrier="  ").status_code in (400, 422)
    wb = openpyxl.Workbook(); wb.active.append(["x"]); b = io.BytesIO(); wb.save(b)
    assert _import(client, h, b.getvalue()).status_code == 400            # no header row
    big = io.BytesIO()
    with zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.bin", b"\0" * (90 * 1024 * 1024))
    assert _import(client, h, big.getvalue()).status_code == 400          # zip bomb
    client.cookies.clear()
    assert _import(client, {}, _xlsx([_row("A B")])).status_code in (401, 403)
