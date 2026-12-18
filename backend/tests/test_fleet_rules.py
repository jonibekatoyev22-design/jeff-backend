"""Fleet-ledger import + R8. Synthetic data only."""
import io
import zipfile
from datetime import datetime

import openpyxl

from tests.test_governance_phase5 import _invite, _owner
from tests.test_policy_sync_and_r5_r6 import _second_tenant_header

SHEET = "DT # 57 || 1123-11292026"
HDR = ["WO #", "RESPONSIBLE PARTY", "CHARGE", "REFUND", "POST DATE ON ACC& FLEET", "PAYMENT METHOD", "APPLIED DT #", "NOTE 1", "NOTE 2"]


def _xlsx(rows, sheet=SHEET):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(["fleet"])
    ws.append(HDR)
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def _imp(client, h, content, week="2026-11-23", **kw):
    return client.post("/api/fleet/import", headers=h, data={"week_start": week, **kw},
                       files={"file": ("f.xlsx", content, "application/octet-stream")})


def _stmt(stmt, name="TADEE BAHATI", deductions=(), other=(), balances=()):
    def sec(title, lines):
        return (title + "\n" + "".join(lines)) if lines else ""
    d = "".join(f"Maintenance                 12/8/2026   {t}   1   ${a:,.2f}   (${a:,.2f})\n" for t, a in deductions)
    o = "".join(f"Reimbursement               12/8/2026   {t}   1   ${a:,.2f}\n" for t, a in other)
    b = "".join(f"(A) Maintenance             ${a:,.2f}\n" for a in balances)
    return f"""K&F Express LLC                 Statement Date: 12/4/2026
Settlement: {stmt}   Driver: {name}   Unit Number: 1
Period Start: 11/23/2026   Period End: 11/29/2026
  Earnings:   $4,730.00   Pay to: K&F EXPRESS LLC
  Net Pay:   $3,000.00
{sec("Deductions", d)}{sec("Other Pay", o)}{sec("Balances", b)}Powered by datatruck.io
"""


def _run(client, h, stmt, raw, driver="d1"):
    r = client.post("/api/files/parse-sections", headers=h, json={"statement_id": stmt, "raw_text": raw, "driver_id": driver, "gross": 4730.0, "run_audit": True})
    assert r.status_code == 200, r.text
    return [a for a in r.json()["alerts"] if a["ruleCode"].startswith("R8")]


def _row(wo, who, ch=None, rf=None, applied="DT # 57"):
    return [wo, who, ch, rf, datetime(2026, 12, 3), "COMCHECK", applied, None, None]


def test_charge_in_deductions_and_refund_in_other_pay_is_clean(client):
    h = _owner(client)
    assert _imp(client, h, _xlsx([_row("WO # 1", "TADEE BAHATI", ch=500.0), _row("WO # 2", "TADEE BAHATI", rf=60.0)])).status_code == 200
    assert _run(client, h, "F-OK", _stmt("F-OK", deductions=[("WO # 1 tires", 500.0)], other=[("WO # 2 refund", 60.0)])) == []


def test_charge_only_in_balances_and_missing_are_flagged(client):
    h = _owner(client)
    _imp(client, h, _xlsx([_row("WO # 1", "TADEE BAHATI", ch=818.27), _row("WO # 3", "TADEE BAHATI", ch=77.0)]))
    a = _run(client, h, "F-B", _stmt("F-B", balances=[818.27]))
    codes = sorted(x["ruleCode"] for x in a)
    assert codes == ["R8_FLEET_ONLY_IN_BALANCES", "R8_FLEET_ROW_MISSING"]
    assert all(x["severity"] == "HIGH" for x in a)


def test_identical_amounts_match_one_to_one(client):
    h = _owner(client)
    _imp(client, h, _xlsx([_row("A", "TADEE BAHATI", ch=100.0), _row("B", "TADEE BAHATI", ch=100.0)]))
    a = _run(client, h, "F-D", _stmt("F-D", deductions=[("one", 100.0)]))
    assert [x["ruleCode"] for x in a] == ["R8_FLEET_ROW_MISSING"]


def test_out_of_scope_rows_never_raise(client):
    h = _owner(client)
    _imp(client, h, _xlsx([_row("A", "TADEE BAHATI", ch=100.0, applied="next batch"), _row("B", "TADEE BAHATI", ch=50.0, applied=None),
                           _row("C", "TADEE BAHATI", ch=60.0, applied="DT # 56"), _row("D", "BROKER", ch=1437.0, applied="DT # 57")]))
    assert _run(client, h, "F-N", _stmt("F-N")) == []


def test_no_ledger_for_week_means_check_does_not_run(client):
    h = _owner(client)
    assert _run(client, h, "F-X", _stmt("F-X", balances=[10.0])) == []


def test_reconcile_rows_are_grouped_by_driver_statement_not_raw_import_order(client):
    h = _owner(client)
    # Import order deliberately puts the alphabetically-later driver's row first,
    # with an unmatched party in between — the report should come back grouped by
    # the driver/statement each row reconciles against (unmatched last), not in
    # this raw spreadsheet row order.
    imp = _imp(client, h, _xlsx([
        _row("A", "ZBRAVO DRIVER", ch=100.0),
        _row("B", "UNKNOWN PARTY", ch=50.0),
        _row("C", "ABERNATHY DRIVER", ch=25.0),
    ])).json()
    _run(client, h, "F-Z", _stmt("F-Z", name="ZBRAVO DRIVER", deductions=[("one", 100.0)]), driver="drv-z")
    _run(client, h, "F-A", _stmt("F-A", name="ABERNATHY DRIVER", deductions=[("one", 25.0)]), driver="drv-a")
    rep = client.get(f"/api/fleet/{imp['id']}/reconcile", headers=h).json()
    assert [r["driverName"] for r in rep["rows"]] == ["ABERNATHY DRIVER", "ZBRAVO DRIVER", None]
    # Each matched row carries the statement id it was traced into, so the UI can
    # link straight to that statement instead of making the accountant search for it.
    by_driver = {r["driverName"]: r for r in rep["rows"] if r["driverName"]}
    assert by_driver["ABERNATHY DRIVER"]["statementId"] == "F-A"
    assert by_driver["ZBRAVO DRIVER"]["statementId"] == "F-Z"


def test_alias_confirmation_links_a_different_spelling_and_report(client):
    h = _owner(client)
    imp = _imp(client, h, _xlsx([_row("A", "BAHATI T TADEE", ch=90.0)])).json()
    _run(client, h, "F-A", _stmt("F-A"), driver="drv-a")
    rep = client.get(f"/api/fleet/{imp['id']}/reconcile", headers=h).json()
    assert rep["summary"] == {"DRIVER_NOT_MATCHED": 1}                      # no auto-matching on a middle initial
    assert client.post("/api/drivers/aliases", headers=h, json={"alias": "BAHATI T TADEE", "driver_id": "drv-a"}).status_code == 200
    rep = client.get(f"/api/fleet/{imp['id']}/reconcile", headers=h).json()
    assert rep["summary"] == {"MISSING": 1}


def test_import_security_revisions_and_isolation(client):
    h = _owner(client)
    user = _invite(client, h, "USER")
    x = _xlsx([_row("A", "TADEE BAHATI", ch=1.0)])
    assert _imp(client, user, x).status_code == 403
    r = _imp(client, h, x)
    assert r.status_code == 200 and r.json()["revision"] == 1 and r.json()["dtNumber"] == 57
    assert _imp(client, h, x).status_code == 409
    assert _imp(client, h, _xlsx([_row("A", "TADEE BAHATI", ch=2.0)])).json()["revision"] == 2
    bid = r.json()["id"]
    h2 = _second_tenant_header(client, h)
    assert client.get("/api/fleet", headers=h2).json() == []
    assert client.get(f"/api/fleet/{bid}/reconcile", headers=h2).status_code == 404
    assert _imp(client, h, b"junk").status_code == 400
    assert _imp(client, h, b"").status_code == 400
    assert _imp(client, h, x, week="2026-11-30").status_code == 400            # no sheet for that week
    assert _imp(client, h, x, week="bad").status_code == 400
    both = _xlsx([_row("A", "TADEE BAHATI", ch=1.0, rf=1.0)])
    rb = _imp(client, h, both)
    assert rb.status_code == 400 or any("BOTH" in w for w in rb.json().get("warnings", []))   # only row skipped => no rows left
    big = io.BytesIO()
    with zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.bin", b"\0" * (90 * 1024 * 1024))
    assert _imp(client, h, big.getvalue()).status_code == 400


def test_unmatched_party_can_be_marked_non_driver_and_is_remembered_next_week(client):
    h = _owner(client)
    imp = _imp(client, h, _xlsx([_row("A", "GULZAT ZHUSSUPOVA", ch=90.0)])).json()
    rep = client.get(f"/api/fleet/{imp['id']}/reconcile", headers=h).json()
    assert rep["summary"] == {"DRIVER_NOT_MATCHED": 1}
    # a note is required — nothing is recorded unexplained
    assert client.post("/api/fleet/parties", headers=h, json={"partyName": "GULZAT ZHUSSUPOVA"}).status_code == 400
    r = client.post("/api/fleet/parties", headers=h, json={"partyName": "GULZAT ZHUSSUPOVA", "note": "Claims/ops staff, not a driver"})
    assert r.status_code == 200 and r.json()["partyKey"]
    rep2 = client.get(f"/api/fleet/{imp['id']}/reconcile", headers=h).json()
    assert rep2["summary"] == {"NOT_A_DRIVER": 1}
    assert rep2["rows"][0]["note"] == "Claims/ops staff, not a driver"
    # a later week's batch with the same party recognizes it automatically, no re-asking
    imp2 = _imp(client, h, _xlsx([_row("B", "Zhussupova, Gulzat", ch=10.0, applied="DT # 58")], sheet="DT # 58 || 1130-12062026"), week="2026-11-30").json()
    rep3 = client.get(f"/api/fleet/{imp2['id']}/reconcile", headers=h).json()
    assert rep3["summary"] == {"NOT_A_DRIVER": 1}
    # admin can list and remove the note, sending it back to needing review
    assert len(client.get("/api/fleet/parties", headers=h).json()) == 1
    note_id = r.json()["id"]
    assert client.delete(f"/api/fleet/parties/{note_id}", headers=h).status_code == 200
    rep4 = client.get(f"/api/fleet/{imp['id']}/reconcile", headers=h).json()
    assert rep4["summary"] == {"DRIVER_NOT_MATCHED": 1}


def test_party_notes_are_admin_only_and_tenant_isolated(client):
    h = _owner(client)
    user = _invite(client, h, "USER")
    assert client.post("/api/fleet/parties", headers=user, json={"partyName": "X", "note": "ok"}).status_code == 403
    r = client.post("/api/fleet/parties", headers=h, json={"partyName": "BROKER CO", "note": "A broker, never a driver"})
    assert r.status_code == 200
    long_note = "x" * 301
    assert client.post("/api/fleet/parties", headers=h, json={"partyName": "Y", "note": long_note}).status_code == 400
    h2 = _second_tenant_header(client, h)
    assert client.get("/api/fleet/parties", headers=h2).json() == []
    assert client.delete(f"/api/fleet/parties/{r.json()['id']}", headers=h2).status_code == 404
    assert client.delete(f"/api/fleet/parties/{r.json()['id']}", headers=user).status_code == 403
