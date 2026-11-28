import sys
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sg_extract as sg  # noqa: E402

PDFS = sorted((ROOT / "data").glob("*.pdf"))


def transaction(amount, *lines):
    day = date(2026, 1, 2)
    return sg.Transaction(day, day, Decimal(amount), list(lines))


def operation_row(**cells):
    return {"date": "02/01/2026", "valeur": "01/01/2026", **cells}


def test_parse_amount():
    assert sg.parse_amount("1.234,56") == Decimal("1234.56")
    with pytest.raises(sg.StatementError):
        sg.parse_amount("1234.56")


def test_multiline_label_and_interim_balance():
    table = sg.Table()
    table.add_row(operation_row(nature="VIR PERM", debit="1.000,00"))
    table.add_row({"nature": "POUR: BENEFICIAIRE TEST"})
    table.add_row({"nature": "*** SOLDE AU 31/12/2025 + 9.999,99 ***"})
    table.add_row({"nature": "MOTIF: Exemple"})

    (only,) = table.transactions
    assert only.amount == Decimal("-1000.00")
    assert only.value == date(2026, 1, 1)
    assert only.memo == "VIR PERM POUR: BENEFICIAIRE TEST MOTIF: Exemple"


@pytest.mark.parametrize(
    "row",
    [
        operation_row(nature="SANS MONTANT"),
        operation_row(nature="DEUX MONTANTS", debit="1,00", credit="1,00"),
        {"nature": "SANS DATE", "debit": "1,00"},
    ],
)
def test_malformed_row_is_rejected(row):
    with pytest.raises(sg.StatementError):
        sg.Table().add_row(row)


def test_check_detects_a_missing_operation():
    table = sg.Table(
        previous_balance=Decimal("10"),
        total_debit=Decimal("3"),
        total_credit=Decimal("0"),
    )
    day = date(2026, 1, 2)
    statement = sg.Statement("1", "2", "3", "4", day, day, Decimal("7"), table)
    with pytest.raises(sg.StatementError, match="total des débits"):
        statement.check()


@pytest.mark.parametrize(
    ("amount", "lines", "kind", "name"),
    [
        ("-1.00", ["CARTE X0000 01/01 BOUTIQUE TEST"], "POS", "BOUTIQUE TEST"),
        ("-20", ["CARTE X0000 RETRAIT DAB 01/01 12H00"], "ATM", "RETRAIT DAB 01/01 12H00"),
        ("-10", ["PRELEVEMENT EUROPEEN 1", "DE: FOURNISSEUR TEST"], "DIRECTDEBIT", "FOURNISSEUR TEST"),
        ("-15", ["000001 VIR PERM", "POUR: M. TEST"], "REPEATPMT", "M. TEST"),
        ("25", ["VIR RECU 1S", "DE: EMETTEUR TEST"], "XFER", "EMETTEUR TEST"),
        ("-5", ["COTISATION TEST"], "FEE", "COTISATION TEST"),
    ],
)
def test_type_and_name(amount, lines, kind, name):
    item = transaction(amount, *lines)
    assert sg.transaction_type(item) == kind
    assert sg.payee_name(item) == name


def test_identical_operations_get_distinct_ids():
    table = sg.Table(transactions=[transaction("-1", "CAFE"), transaction("-1", "CAFE")])
    day = date(2026, 1, 2)
    statement = sg.Statement("1", "2", "3", "4", day, day, Decimal("0"), table)

    document = sg.build_ofx(statement)
    root = ET.fromstring(document[document.index("<OFX>") :])
    ids = [element.text for element in root.iter("FITID")]
    assert len(set(ids)) == 2
    assert sg.build_ofx(statement) == document


@pytest.mark.skipif(not PDFS, reason="aucun relevé dans data/")
def test_real_statements_balance_and_chain():
    # read_statement lève une erreur si les totaux ne concordent pas.
    statements = [sg.read_statement(path) for path in PDFS]
    statements.sort(key=lambda s: s.end)
    for before, after in zip(statements, statements[1:]):
        assert before.new_balance == after.table.previous_balance
