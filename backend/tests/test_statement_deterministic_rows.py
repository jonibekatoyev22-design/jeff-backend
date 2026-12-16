"""Tests for app/parsers/sections.py::statement_text_to_rows() — the
AI-free row generator for the "statements" AI-import resource, added so a
recognized DataTruck.io-style export never needs a Claude API call (and
never trips the AI reader's page-count ceiling / rate-limit / timeout
failure modes) to produce importable rows. Built against the same real
pdftotext -layout fixtures already used in test_sections.py, plus a second
Earnings-table layout variant (per-mile rate, no percentage) seen on real
Uni Trans LLC statements but not covered by TADEE_RAW.
"""
from app.parsers.sections import statement_text_to_rows
from tests.test_sections import TADEE_RAW, TWO_STATEMENTS_RAW

# Same statement shape as TADEE_RAW but with the OTHER real Earnings-table
# layout: "Loaded miles | Loaded rate ($/mi) | Empty miles | Total miles |
# Total amount" instead of "Load gross | Rate% | Empty miles | Total
# amount" — no percentage column at all, which is what previously made this
# layout easy to mis-parse (the "gross"/"rate%" fields must come back "",
# never guessed, per the zero-fabrication rule the AI reader itself follows).
PERMILE_RAW = """                          K&F Express LLC                                                                            Statement Date:                   12/4/2026
                                                                                                                     Period Start:                    11/23/2026

                                                                                                                     Period End:                      11/29/2026
                          134 Enchanted Pkwy Suite 204A,
                                                                                                                     Check Date:                       12/6/2026
                          Manchester, MO 63021

                                                                  Driver Pay Settlement
Settlement: ST-025664                              Batch ID: SB-000272               Driver: PASCAL IRANKUNDA                                 Unit Number: 251700

  Earnings:                                                      $946.54                 Pay to:                                     PASCAL IRANKUNDA
  Advances:                                                        $0.00

  Reimbursements:                                                  $0.00

  Deductions:                                                      $0.00
  Other pay:                                                       $0.00

  Net Pay:                                                       $946.54


                                                                             Earnings
Trip ID              PU               DEL              PU date       DEL date                Loaded rate    Empty miles    Total miles
                                                                                   miles

TR-025664-01         Denton,TX        Frederick,MD     11/25/2026    12/2/2026     1,352.2   $0.70          0              1,352.2       $946.54

Total:                                                                             1,352.2                  0              1,352.2       $946.54



                                                                             Balances
Description                 Total amount                Note



Powered by datatruck.io
"""


def test_statement_text_to_rows_covers_loads_deductions_other_pay():
    rows = statement_text_to_rows(TADEE_RAW)
    assert rows is not None
    kinds = {r["row_kind"] for r in rows}
    assert kinds == {"load", "deduction", "other_pay"}
    assert all(r["driver_name"] == "TADEE BAHATI" for r in rows)
    assert all(r["stmt_id"] == "ST-009170" for r in rows)
    assert all(r["period_start"] == "2026-11-23" for r in rows)


def test_statement_text_to_rows_load_row_percentage_variant():
    rows = statement_text_to_rows(TADEE_RAW)
    load = next(r for r in rows if r["load_id"] == "TR-025247-01")
    assert load["row_kind"] == "load"
    assert load["gross"] == "2000.00"
    assert load["rate"] == "86"
    assert load["miles"] == "57.1"
    assert load["pay"] == "1720.00"


def test_statement_text_to_rows_load_row_per_mile_variant_no_fabricated_rate():
    rows = statement_text_to_rows(PERMILE_RAW)
    assert rows is not None
    load = next(r for r in rows if r["load_id"] == "TR-025664-01")
    assert load["row_kind"] == "load"
    assert load["pay"] == "946.54"
    assert load["miles"] == "1352.2"
    # No percentage column exists in this layout — must stay blank, never guessed.
    assert load["rate"] == ""
    assert load["gross"] == ""


def test_statement_text_to_rows_deduction_amount_always_positive():
    rows = statement_text_to_rows(TADEE_RAW)
    deductions = [r for r in rows if r["row_kind"] == "deduction"]
    assert len(deductions) == 5
    assert all(float(r["amount"]) > 0 for r in deductions)
    assert any("Prepass" in r["label"] for r in deductions)


def test_statement_text_to_rows_other_pay_wrapped_description():
    rows = statement_text_to_rows(TADEE_RAW)
    other = [r for r in rows if r["row_kind"] == "other_pay"]
    assert len(other) == 1
    assert other[0]["amount"] == "700.00"
    assert "TRAILER# H19222" in other[0]["label"]


def test_statement_text_to_rows_balances_never_emitted_as_rows():
    rows = statement_text_to_rows(TADEE_RAW)
    # Balances/Escrow lines are not loads/deductions/other-pay — must never
    # leak into the row list (matches the AI reader's own RESOURCES guidance:
    # never output balance-forward/YTD lines as rows).
    assert not any("Escrow" in r.get("label", "") and r["row_kind"] != "deduction" for r in rows)


def test_statement_text_to_rows_multi_statement_file_keeps_each_driver_separate():
    rows = statement_text_to_rows(TWO_STATEMENTS_RAW)
    assert rows is not None
    drivers = {r["driver_name"] for r in rows}
    assert drivers == {"TADEE BAHATI", "JOHN DOE"}
    stmt_ids = {r["stmt_id"] for r in rows}
    assert stmt_ids == {"ST-009170", "ST-009171"}


def test_statement_text_to_rows_returns_none_for_unrecognized_format():
    assert statement_text_to_rows("Just some random text with no statement structure at all.") is None


def test_statement_text_to_rows_no_row_ever_missing_a_driver_name():
    for fixture in (TADEE_RAW, PERMILE_RAW, TWO_STATEMENTS_RAW):
        rows = statement_text_to_rows(fixture)
        assert rows is not None
        assert all(r["driver_name"] for r in rows)
