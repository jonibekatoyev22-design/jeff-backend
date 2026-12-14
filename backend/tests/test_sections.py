"""Tests for app/parsers/sections.py — the statement text splitter/parser
used by the Universal Audit Engine (Phase 2/3). No coverage existed for this
module before; these are built against real pdftotext -layout output from
actual DataTruck.io settlement PDFs seen during this project (not synthetic
data), per the module's own stated design goal.
"""
import os

from app.parsers.sections import (
    parse_statement_header,
    parse_statement_text,
    split_statements_by_header,
    split_statements_with_ids,
)

_FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")

TADEE_RAW = """                          K&F Express LLC                                                                            Statement Date:                   12/4/2026
                                                                                                                     Period Start:                    11/23/2026

                                                                                                                     Period End:                      11/29/2026
                          134 Enchanted Pkwy Suite 204A,
                                                                                                                     Check Date:                       12/6/2026
                          Manchester, MO 63021

                                                                  Driver Pay Settlement
Settlement: ST-009170                              Batch ID: SB-000272               Driver: TADEE BAHATI                                 Unit Number: 271300F

  Earnings:                                                    $4,730.00                 Pay to:                                     BTK TRANSPORT LLC
  Advances:                                                        $0.00

  Reimbursements:                                                  $0.00

  Deductions:                                              ($4,846.66)
  Other pay:                                                     $700.00

  Net Pay:                                                       $583.34


                                                                              Earnings
Trip ID              PU                    DEL                   PU date         DEL date          Load gross      Rate            Empty miles      Total amount

TR-025247-01         Sussex,WI             Akron,OH              11/23/2026      11/24/2026        $2,000.00       86%             57.1             $1,720.00

TR-025378-01         Evansville,IN         West Henrietta,NY     11/25/2026      11/30/2026        $3,500.00       86%             444.3            $3,010.00

Total:                                                                                             $5,500.00                       501.4            $4,730.00



                                                                             Deductions
Deduction type              Date                 Description                                            Quantity          Rate                   Total amount

Prepass                     11/23/2026           PrePass                                                1                 $3.75                  ($3.75)

Ifta                        11/23/2026           IFTA                                                   1                 $45.00                 ($45.00)

Administrative Fee          11/23/2026           Admin Fee                                              1                 $100.00                ($100.00)

Trailer Rental Fee          11/23/2026           Trailer Fee                                            1                 $250.00                ($250.00)

Insurance                   11/23/2026           Insurance                                              1                 $450.00                ($450.00)

Total:                                                                                                                                           ($4,846.66)



                                                                              Other Pay
Other pay                   Date                 Description                                            Quantity          Rate                   Total amount

                                                 TRAILER# H19222|| $700 for picking up trailer date:
Other                       12/6/2026                                                                   1                 $700.00                $700.00
                                                 11/26/2026//RAY approved

Total:                                                                                                                                           $700.00



                                     Balances
Description                 Total amount                Note

(L) Escrow                  ($1,000.00)                 Escrow




Powered by datatruck.io
"""

TWO_STATEMENTS_RAW = (
    TADEE_RAW
    + "\n\n\n"
    + TADEE_RAW.replace("ST-009170", "ST-009171").replace("TADEE BAHATI", "JOHN DOE")
)


def test_parse_statement_header_extracts_core_fields():
    header = parse_statement_header(TADEE_RAW)
    assert header["statement_id"] == "ST-009170"
    assert header["driver_name"] == "TADEE BAHATI"
    assert header["unit_number"] == "271300F"
    assert header["period_start"] == "11/23/2026"
    assert header["period_end"] == "11/29/2026"
    assert header["earnings"] == 4730.00
    assert header["deductions"] == 4846.66
    assert header["other_pay"] == 700.00
    assert header["net_pay"] == 583.34


def test_parse_statement_text_balances_section_captured():
    parsed = parse_statement_text(TADEE_RAW)
    assert len(parsed.balances) == 1
    assert "Escrow" in parsed.balances[0].raw
    assert parsed.balances[0].amount == 1000.00


def test_parse_statement_text_other_pay_wrapped_description_merged():
    # This description wraps across 3 physical lines, with the amount landing
    # on the MIDDLE line rather than the last one:
    #   "TRAILER# H19222|| $700 for picking up trailer date:"
    #   "Other   12/6/2026   ...   $700.00   $700.00"      <- amount here
    #   "11/26/2026//RAY approved"
    # The buffering in flush_pending() only looks BACKWARD from an
    # amount-bearing line, so the trailing continuation after the amount
    # ("RAY approved") isn't captured — a known limitation (tracked
    # separately), distinct from the leading-wrap case this is really
    # guarding, which is the common one (a long Maintenance/WO note wrapping
    # BEFORE its amount, which this does handle correctly).
    parsed = parse_statement_text(TADEE_RAW)
    assert len(parsed.other_pay) == 1
    row = parsed.other_pay[0]
    assert "TRAILER# H19222" in row.raw
    assert "picking up trailer" in row.raw
    assert row.amount == 700.00


def test_parse_statement_text_deductions_and_totals():
    parsed = parse_statement_text(TADEE_RAW)
    labels = [d.raw for d in parsed.deductions]
    assert any("Prepass" in l for l in labels)
    assert any("Insurance" in l for l in labels)
    assert len(parsed.deductions) == 5  # Total: line must NOT be counted as a 6th row
    assert parsed.section_totals["deductions"] == 4846.66
    assert parsed.section_totals["earnings"] == 4730.00


def test_deductions_header_without_note_column_is_skipped_not_merged():
    # A real-world Deductions column header can come as a plain
    # "Description   Total amount" (no Balances-style Note column). Without
    # recognizing this as a header row, it gets buffered as a stray
    # description fragment and glued onto the first real data row — silently
    # corrupting that row's text (and breaking anything that name-matches or
    # prefix-matches it, e.g. R7's fuel/toll sub-ledger check).
    raw = """K&F Express LLC                 Statement Date: 12/4/2026
Settlement: ST-HDR   Driver: TADEE BAHATI   Unit Number: 271300F
  Deductions:   ($150.00)
Deductions
Description                 Total amount
Truck Lease                 ($150.00)
Powered by datatruck.io
"""
    parsed = parse_statement_text(raw)
    assert len(parsed.deductions) == 1
    assert parsed.deductions[0].raw.strip() == "Truck Lease                 ($150.00)"
    assert parsed.deductions[0].amount == 150.00


def test_split_single_statement_file_returns_one_chunk():
    chunks = split_statements_by_header(TADEE_RAW)
    assert len(chunks) == 1
    assert "ST-009170" in chunks[0]


def test_split_combined_batch_file_returns_one_chunk_per_statement():
    chunks = split_statements_by_header(TWO_STATEMENTS_RAW)
    assert len(chunks) == 2
    assert "ST-009170" in chunks[0] and "TADEE BAHATI" in chunks[0]
    assert "ST-009171" in chunks[1] and "JOHN DOE" in chunks[1]
    # Each chunk's own Balances section still parses correctly in isolation
    assert parse_statement_text(chunks[0]).balances[0].amount == 1000.00
    assert parse_statement_text(chunks[1]).balances[0].amount == 1000.00


def test_split_statements_with_ids_keys_by_real_statement_id():
    by_id = split_statements_with_ids(TWO_STATEMENTS_RAW)
    assert set(by_id.keys()) == {"ST-009170", "ST-009171"}
    assert "TADEE BAHATI" in by_id["ST-009170"]
    assert "JOHN DOE" in by_id["ST-009171"]


def test_statement_id_matches_despite_tt_ligature_glyph():
    # Real-world regression (Uni Trans LLC statements, Dec 2026): that
    # carrier's PDF embeds a subsetted font where the "tt" pair in
    # "Settlement:" is collapsed into one ligature glyph that pdfplumber/
    # pdftotext extract as a private-use-area Unicode codepoint, so the raw
    # text never contains a literal "Settlement:" substring. Before this was
    # handled, split_statements_with_ids silently returned {} for every one
    # of that carrier's statements even though the text layer was otherwise
    # perfectly readable (and even though "Statement Date:" — no "tt" in it —
    # matched fine, so the chunk boundaries were found, just not the ID).
    ligature_raw = (
        "Uni Trans LLC Statement Date: 12/4/2026\n"
        "Period Start: 11/23/2026\nPeriod End: 11/29/2026\nCheck Date: 12/6/2026\n"
        "Driver Pay Selement\n"
        "Selement: ST-009230 Batch ID: SB-000273 Driver: UNIT 4065 ABDURASHID YAKUBOV Unit Number: None\n"
        "Net Pay: $1,458.00\n"
    )
    header = parse_statement_header(ligature_raw)
    assert header["statement_id"] == "ST-009230"
    by_id = split_statements_with_ids(ligature_raw)
    assert set(by_id.keys()) == {"ST-009230"}


def test_split_with_no_statement_date_line_falls_back_to_one_chunk():
    text = "Just rows of data, no header fields printed anywhere in this file.\nRow 1\nRow 2"
    chunks = split_statements_by_header(text)
    assert chunks == [text]
    assert split_statements_with_ids(text) == {}


def test_split_empty_text_returns_no_chunks():
    assert split_statements_by_header("") == []
    assert split_statements_by_header(None) == []
