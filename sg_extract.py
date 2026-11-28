# /// script
# requires-python = ">=3.11"
# dependencies = ["click>=8.1", "pdfplumber>=0.11"]
# ///
"""Convertit des relevés de compte Société Générale (PDF) en fichiers OFX."""

import hashlib
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import click
import pdfplumber

# Bords verticaux de la table, en points PDF :
# Date | Valeur | Nature de l'opération | Débit | Crédit
COLUMN_EDGES = (28.3, 74.2, 119.8, 402.0, 485.0, 566.9)
COLUMNS = ("date", "valeur", "nature", "debit", "credit")

DATE_RE = re.compile(r"\d{2}/\d{2}/\d{4}")
AMOUNT_RE = re.compile(r"\d{1,3}(?:\.\d{3})*,\d{2}")
ACCOUNT_RE = re.compile(r"n°\s*(\d{5})\s+(\d{5})\s+(\d{11})\s+(\d{2})")
PERIOD_RE = re.compile(r"du\s+(\d{2}/\d{2}/\d{4})\s+au\s+(\d{2}/\d{2}/\d{4})")
NEW_BALANCE_RE = re.compile(
    rf"NOUVEAU\s+SOLDE\s+AU\s+\d{{2}}/\d{{2}}/\d{{4}}\s+([+-])\s*({AMOUNT_RE.pattern})"
)


class StatementError(Exception):
    """Relevé illisible ou incohérent."""


@dataclass
class Transaction:
    posted: date
    value: date
    amount: Decimal  # négatif au débit
    lines: list[str] = field(default_factory=list)

    @property
    def memo(self) -> str:
        return " ".join(self.lines)


@dataclass
class Table:
    """Contenu de la table des opérations, alimentée ligne par ligne."""

    transactions: list[Transaction] = field(default_factory=list)
    previous_balance: Decimal | None = None
    total_debit: Decimal | None = None
    total_credit: Decimal | None = None

    def add_row(self, row: dict[str, str]) -> None:
        nature = row.get("nature", "")
        debit, credit = row.get("debit", ""), row.get("credit", "")
        # Les libellés des lignes de solde débordent sur la colonne « Valeur ».
        text = " ".join(row[c] for c in ("date", "valeur", "nature") if c in row)

        if "SOLDE PRÉCÉDENT" in text:
            self.previous_balance = (
                parse_amount(credit) if credit else -parse_amount(debit)
            )
        elif "TOTAUX DES MOUVEMENTS" in text:
            self.total_debit = parse_amount(debit)
            self.total_credit = parse_amount(credit)
        elif text.startswith("***"):  # solde intermédiaire (fin d'année)
            return
        elif "date" in row or "valeur" in row:
            if bool(debit) == bool(credit):
                raise StatementError(f"montant absent ou en double : {row}")
            self.transactions.append(
                Transaction(
                    posted=parse_date(row.get("date", "")),
                    value=parse_date(row.get("valeur", "")),
                    amount=parse_amount(credit) if credit else -parse_amount(debit),
                    lines=[nature] if nature else [],
                )
            )
        elif debit or credit:
            raise StatementError(f"montant sans date : {row}")
        elif nature:
            if not self.transactions:
                raise StatementError(f"libellé sans opération : {nature}")
            self.transactions[-1].lines.append(nature)


@dataclass
class Statement:
    bank_id: str
    branch_id: str
    account_id: str
    account_key: str
    start: date
    end: date
    new_balance: Decimal
    table: Table

    @property
    def transactions(self) -> list[Transaction]:
        return self.table.transactions

    def check(self) -> None:
        """Vérifie que les opérations lues concordent avec les totaux du relevé."""
        table = self.table
        if table.previous_balance is None:
            raise StatementError("solde précédent introuvable")
        if table.total_debit is None or table.total_credit is None:
            raise StatementError("totaux des mouvements introuvables")

        zero = Decimal(0)
        debit = -sum((t.amount for t in self.transactions if t.amount < 0), zero)
        credit = sum((t.amount for t in self.transactions if t.amount > 0), zero)
        for label, computed, expected in (
            ("total des débits", debit, table.total_debit),
            ("total des crédits", credit, table.total_credit),
            ("nouveau solde", table.previous_balance + credit - debit, self.new_balance),
        ):
            if computed != expected:
                raise StatementError(
                    f"{label} : {computed} calculé, {expected} sur le relevé"
                )


def parse_amount(text: str) -> Decimal:
    if not AMOUNT_RE.fullmatch(text):
        raise StatementError(f"montant invalide : {text!r}")
    return Decimal(text.replace(".", "").replace(",", "."))


def parse_date(text: str) -> date:
    if not DATE_RE.fullmatch(text):
        raise StatementError(f"date invalide : {text!r}")
    return datetime.strptime(text, "%d/%m/%Y").date()


def table_rows(page) -> list[dict[str, str]]:
    """Lignes de la table d'une page, sous forme {colonne: texte}."""
    words = page.extract_words(x_tolerance=1)
    header = next((w for w in words if w["text"] == "Valeur"), None)
    if header is None:
        return []

    # La table s'arrête où s'arrêtent ses traits verticaux.
    borders = [
        shape["bottom"]
        for shape in page.lines + page.rects
        if shape["width"] < 2 and any(abs(shape["x0"] - x) < 1 for x in COLUMN_EDGES)
    ]
    if not borders:
        raise StatementError(f"page {page.page_number} : bords de table introuvables")
    bottom = max(borders)

    lines: list[list[dict]] = []
    inside = (
        w
        for w in words
        if header["bottom"] < w["top"] < bottom
        and COLUMN_EDGES[0] <= (w["x0"] + w["x1"]) / 2 <= COLUMN_EDGES[-1]
    )
    for word in sorted(inside, key=lambda w: w["top"]):
        if lines and word["top"] - lines[-1][0]["top"] < 3:
            lines[-1].append(word)
        else:
            lines.append([word])

    rows = []
    for line in lines:
        cells: dict[str, list[str]] = {}
        for word in sorted(line, key=lambda w: w["x0"]):
            middle = (word["x0"] + word["x1"]) / 2
            index = sum(middle > edge for edge in COLUMN_EDGES[1:-1])
            cells.setdefault(COLUMNS[index], []).append(word["text"])
        rows.append({name: " ".join(parts) for name, parts in cells.items()})
    return rows


def read_statement(path: Path) -> Statement:
    table = Table()
    texts = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            texts.append(page.extract_text(x_tolerance=1))
            for row in table_rows(page):
                table.add_row(row)

    text = "\n".join(texts)
    account = ACCOUNT_RE.search(text)
    period = PERIOD_RE.search(text)
    balance = NEW_BALANCE_RE.search(text)
    if not (account and period and balance):
        raise StatementError("numéro de compte, période ou nouveau solde introuvable")

    sign = -1 if balance[1] == "-" else 1
    statement = Statement(
        *account.groups(),
        start=parse_date(period[1]),
        end=parse_date(period[2]),
        new_balance=sign * parse_amount(balance[2]),
        table=table,
    )
    statement.check()
    return statement


def payee_name(transaction: Transaction) -> str:
    first = transaction.lines[0] if transaction.lines else ""
    if first.startswith("CARTE "):
        name = re.sub(r"^CARTE X\d+\s+(\d{2}/\d{2}\s+)?", "", first)
    else:
        matches = (
            re.match(r"(?:DE|POUR|POUR CPTE DE):\s*(.+)", line)
            for line in transaction.lines
        )
        name = next((m[1] for m in matches if m), first)
    return name[:32].strip() or "INCONNU"


def transaction_type(transaction: Transaction) -> str:
    label = re.sub(r"^\d+\s+", "", transaction.memo)
    debit = transaction.amount < 0
    if debit and label.startswith(("FRAIS", "COTISATION", "ABON ", "OPTION ")):
        return "FEE"
    if debit and "RETRAIT DAB" in label:
        return "ATM"
    if debit and label.startswith("CARTE "):
        return "POS"
    if debit and label.startswith("PRELEVEMENT"):
        return "DIRECTDEBIT"
    if debit and label.startswith("VIR PERM"):
        return "REPEATPMT"
    if label.startswith("VIR "):
        return "XFER"
    return "DEBIT" if debit else "CREDIT"


def _add(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    element = ET.SubElement(parent, tag)
    element.text = text
    return element


def _status(parent: ET.Element) -> None:
    status = _add(parent, "STATUS")
    _add(status, "CODE", "0")
    _add(status, "SEVERITY", "INFO")


def _ofx_date(value: date) -> str:
    return value.strftime("%Y%m%d")


def build_ofx(statement: Statement) -> str:
    root = ET.Element("OFX")

    signon = _add(_add(root, "SIGNONMSGSRSV1"), "SONRS")
    _status(signon)
    _add(signon, "DTSERVER", _ofx_date(statement.end))
    _add(signon, "LANGUAGE", "FRA")

    response = _add(_add(root, "BANKMSGSRSV1"), "STMTTRNRS")
    _add(response, "TRNUID", "1")
    _status(response)
    body = _add(response, "STMTRS")
    _add(body, "CURDEF", "EUR")

    account = _add(body, "BANKACCTFROM")
    _add(account, "BANKID", statement.bank_id)
    _add(account, "BRANCHID", statement.branch_id)
    _add(account, "ACCTID", statement.account_id)
    _add(account, "ACCTTYPE", "CHECKING")
    _add(account, "ACCTKEY", statement.account_key)

    listing = _add(body, "BANKTRANLIST")
    _add(listing, "DTSTART", _ofx_date(statement.start))
    _add(listing, "DTEND", _ofx_date(statement.end))

    seen: Counter[str] = Counter()
    for transaction in statement.transactions:
        # Identifiant stable d'une exécution à l'autre ; le rang distingue
        # deux opérations strictement identiques.
        key = "|".join(
            (
                statement.account_id,
                _ofx_date(transaction.posted),
                _ofx_date(transaction.value),
                f"{transaction.amount:.2f}",
                transaction.memo,
            )
        )
        seen[key] += 1
        fit_id = hashlib.sha1(f"{key}|{seen[key]}".encode()).hexdigest()

        entry = _add(listing, "STMTTRN")
        _add(entry, "TRNTYPE", transaction_type(transaction))
        _add(entry, "DTPOSTED", _ofx_date(transaction.posted))
        _add(entry, "DTAVAIL", _ofx_date(transaction.value))
        _add(entry, "TRNAMT", f"{transaction.amount:.2f}")
        _add(entry, "FITID", fit_id)
        _add(entry, "NAME", payee_name(transaction))
        _add(entry, "MEMO", transaction.memo[:255])

    ledger = _add(body, "LEDGERBAL")
    _add(ledger, "BALAMT", f"{statement.new_balance:.2f}")
    _add(ledger, "DTASOF", _ofx_date(statement.end))

    ET.indent(root)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<?OFX OFXHEADER="200" VERSION="220" SECURITY="NONE" '
        'OLDFILEUID="NONE" NEWFILEUID="NONE"?>\n'
        + ET.tostring(root, encoding="unicode")
        + "\n"
    )


@click.command()
@click.argument(
    "sources", nargs=-1, required=True, type=click.Path(exists=True, path_type=Path)
)
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Répertoire de sortie (par défaut : à côté de chaque PDF).",
)
def main(sources: tuple[Path, ...], output_dir: Path | None) -> None:
    """Convertit des relevés SG en OFX, un fichier par PDF.

    SOURCES : fichiers PDF ou répertoires qui en contiennent.
    """
    pdfs: list[Path] = []
    for source in sources:
        if source.is_dir():
            pdfs += sorted(p for p in source.iterdir() if p.suffix.lower() == ".pdf")
        else:
            pdfs.append(source)
    if not pdfs:
        raise click.ClickException("aucun fichier PDF trouvé")

    if output_dir:
        output_dir.mkdir(parents=True, exist_ok=True)

    failures = 0
    for pdf in pdfs:
        try:
            statement = read_statement(pdf)
            target = (output_dir or pdf.parent) / f"{pdf.stem}.ofx"
            target.write_text(build_ofx(statement), encoding="utf-8")
        except Exception as error:  # un fichier en échec n'arrête pas les autres
            failures += 1
            click.echo(f"ERREUR {pdf} : {error}", err=True)
            continue
        click.echo(
            f"{pdf.name} -> {target} : {len(statement.transactions)} opérations, "
            f"solde {statement.table.previous_balance} -> {statement.new_balance}"
        )

    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
