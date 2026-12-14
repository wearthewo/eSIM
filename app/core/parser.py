"""Parse uploaded CSV/XLSX bytes into ``EsimRecord`` objects.

Everything is read from memory. Uploads are never written to disk. Every cell
is kept as ``str``, and identifiers are never coerced to numbers.

Accepted activation forms (at least one is required):
  * ``activation_code``: the full LPA string, e.g. ``LPA:1$host$MATCHING-ID``
  * ``smdp_address`` + ``matching_id``: combined via ``build_activation_code``

Light normalization happens here (the validator stays strict):
  * every cell is trimmed; empty optional fields become ``None``
  * a case-insensitive ``lpa:1$`` prefix becomes ``LPA:1$`` (nothing else changes)
  * MSISDN loses spaces, dashes and parentheses (a leading ``+`` is kept)
  * ICCID and IMSI are trimmed only
  * email (optional column) is trimmed and its domain is lower-cased

Never log activation codes, confirmation codes, or file contents. ``ParseError``
messages name rows and columns only, never cell values.

Size and decompression bombs (a small upload that costs a lot of memory or CPU):

  * XLSX, before openpyxl opens it (``_check_archive``): the sizes the zip declares
    (``zipfile`` stops at the declared size and checks the CRC, so they are binding):
    at most ``XLSX_MAX_MEMBERS`` members, ``XLSX_MAX_MEMBER_BYTES`` per member and
    ``XLSX_MAX_TOTAL_BYTES`` in total unpacked, and no member over
    ``XLSX_RATIO_MIN_BYTES`` compressed more than ``XLSX_MAX_RATIO`` times. Then every
    member that looks like XML is streamed through expat (constant memory, no tree):
    a DOCTYPE is refused, no part may have more ``<row>`` elements than the row limit plus
    ``MAX_EMPTY_ROWS``, no row more than ``MAX_COLUMNS`` cells (openpyxl builds a whole
    row before ``max_col`` applies), and the elements plus twice the
    attributes, per member and in total, stay within ``XLSX_MAX_MEMBER_NODES`` and
    ``XLSX_MAX_NODES`` (openpyxl builds a full tree of several parts, and reads every
    sheet up to its ``<dimension>`` when it loads).
  * Rows read, blank ones included, stop at the row limit plus ``MAX_EMPTY_ROWS``.
    openpyxl yields an empty row for every row number skipped, so ``<row r="5000000">``
    alone would cost millions of iterations.
  * Known columns hold at most ``MAX_CELL_CHARS`` characters; CSV rows at most
    ``MAX_COLUMNS`` fields. CSV is read row by row, never as a list of every row.
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from xml.parsers import expat

from app.core.models import EsimRecord, ParseError
from app.core.numbers import thousands

MAX_ROWS = 10_000
MAX_EMPTY_ROWS = 10_000  # rows read beyond the row limit before a file is refused
MAX_COLUMNS = 16_384  # cells per row (Excel's own maximum)
MAX_CELL_CHARS = 1_000  # characters in a known column's cell
# XLSX packages, checked before openpyxl opens them. A realistic 10,000-row, 9-column
# workbook unpacks to about 7 MB at a ratio of about 15, with about 0.3 M elements.
XLSX_MAX_MEMBERS = 1_000
XLSX_MAX_MEMBER_BYTES = 32 * 1024 * 1024
XLSX_MAX_TOTAL_BYTES = 64 * 1024 * 1024
XLSX_MAX_RATIO = 100
XLSX_RATIO_MIN_BYTES = 1024 * 1024  # smaller members are not checked for their ratio
# Elements + 2 x attributes: a full tree costs about 80 bytes per element and 140 per
# attribute, so a member at the cap stays under about 160 MB even if openpyxl builds it.
XLSX_MAX_MEMBER_NODES = 2_000_000
XLSX_MAX_NODES = 3_000_000
_SCAN_CHUNK_BYTES = 64 * 1024

MSG_XLSX_CORRUPT = "The XLSX file is corrupt or not a valid workbook."
MSG_XLSX_ADVICE = "Save it again from your spreadsheet program, or upload the data as CSV."
SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({".csv", ".xlsx"})
REQUIRED_COLUMNS: frozenset[str] = frozenset({"iccid"})
ACTIVATION_FULL_COLUMN = "activation_code"
ACTIVATION_SPLIT_COLUMNS: tuple[str, str] = ("smdp_address", "matching_id")
OPTIONAL_COLUMNS: frozenset[str] = frozenset(
    {"confirmation_code", "imsi", "msisdn", "customer_name", "plan_name", "email"}
)
EMAIL_COLUMN = "email"
KNOWN_COLUMNS: frozenset[str] = (
    REQUIRED_COLUMNS
    | {ACTIVATION_FULL_COLUMN}
    | frozenset(ACTIVATION_SPLIT_COLUMNS)
    | OPTIONAL_COLUMNS
)
# XLSX cells in these columns must be stored as text (numbers may have lost digits).
IDENTIFIER_COLUMNS: frozenset[str] = frozenset(
    {"iccid", "imsi", "msisdn", "activation_code", "matching_id", "confirmation_code"}
)

LPA_PREFIX = "LPA:1$"
_MSISDN_SEPARATORS = re.compile(r"[ \-()]")

Cell = str | None


@dataclass(frozen=True, slots=True)
class ParsedUpload:
    """The parsed records plus the known columns found in the header row."""

    records: list[EsimRecord]
    columns: frozenset[str]

    @property
    def has_email(self) -> bool:
        """True when the file has an ``email`` column (even if every cell is empty)."""
        return EMAIL_COLUMN in self.columns


def parse_table(data: bytes, filename: str, *, max_rows: int | None = None) -> ParsedUpload:
    """Pick the parser from the file extension; return the records and the columns present.

    ``max_rows`` defaults to ``MAX_ROWS`` (the product limit); the web app passes its
    setting, which only benchmarks raise. Raises ``ParseError`` for unsupported
    extensions, unreadable content or too many rows.
    """
    extension = os.path.splitext(filename or "")[1].lower()
    if extension == ".csv":
        return _parse_csv(data, max_rows)
    if extension == ".xlsx":
        return _parse_xlsx(data, max_rows)
    raise ParseError("Unsupported file type. Upload a .csv or .xlsx file.")


def parse_upload(data: bytes, filename: str) -> list[EsimRecord]:
    """``parse_table`` without the column information: just the parsed records."""
    return parse_table(data, filename).records


def parse_csv(data: bytes) -> list[EsimRecord]:
    """Parse CSV bytes with the stdlib ``csv`` module.

    Decodes UTF-8 (BOM allowed), detects ``,`` or ``;`` delimiters, trims
    whitespace, skips rows whose known columns are all empty (values in unknown
    columns are ignored, as in ``parse_xlsx``), and enforces ``MAX_ROWS``. All cells stay
    ``str``. Raises ``ParseError``.
    """
    return _parse_csv(data).records


def _parse_csv(data: bytes, max_rows: int | None = None) -> ParsedUpload:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ParseError("The CSV file is not valid UTF-8 text.") from None

    if not text.strip():
        raise ParseError("The file is empty: no header row found.")

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=_detect_delimiter(text))
    rows = _csv_rows(reader)  # one row at a time: never a list of every row
    header = [cell.strip() for cell in next(rows, [])]
    columns = normalize_headers(header)
    numbered = ((number, [_trim(c) for c in row]) for number, row in enumerate(rows, start=2))
    return ParsedUpload(_build_records(numbered, columns, max_rows), frozenset(columns))


def _csv_rows(reader: Iterator[list[str]]) -> Iterator[list[str]]:
    """The reader's rows; ``ParseError`` for unreadable CSV or a row over ``MAX_COLUMNS``."""
    number = 0
    while True:
        try:
            row = next(reader)
        except StopIteration:
            return
        except csv.Error:
            raise ParseError("The CSV file could not be read.") from None
        number += 1
        if len(row) > MAX_COLUMNS:
            raise ParseError(_too_wide(number))
        yield row


def parse_xlsx(data: bytes) -> list[EsimRecord]:
    """Parse the first worksheet of an XLSX workbook with openpyxl.

    Opens it with ``read_only=True, data_only=True``. If an identifier cell
    (ICCID, IMSI, MSISDN, activation code, matching ID, confirmation code) is
    stored as anything other than text, it raises ``ParseError`` naming the row
    and column rather than converting, because float storage may already have
    lost digits. Enforces ``MAX_ROWS``.

    Rows are streamed: reading stops as soon as row ``MAX_ROWS + 1`` is seen,
    and only columns that map to known headers are read. Values in unknown
    columns are never looked at, so a row with data only there counts as blank.
    """
    return _parse_xlsx(data).records


def _parse_xlsx(data: bytes, max_rows: int | None = None) -> ParsedUpload:
    from openpyxl import load_workbook

    limit = MAX_ROWS if max_rows is None else max_rows
    _check_archive(data, row_limit=limit + MAX_EMPTY_ROWS)  # before openpyxl reads anything
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise ParseError(MSG_XLSX_CORRUPT) from None

    try:
        if not workbook.worksheets:
            raise ParseError("The workbook has no worksheets.")
        sheet = workbook.worksheets[0]

        header_rows = list(_guard(sheet.iter_rows(min_row=1, max_row=1, values_only=True)))
        if not header_rows:
            raise ParseError("The first worksheet is empty: no header row found.")
        header = ["" if v is None else str(v).strip() for v in header_rows[0]]
        columns = normalize_headers(header)

        # Only the columns up to the last known header are read, and only known ones are kept.
        width = max(columns.values()) + 1
        names_by_index = {index: name for name, index in columns.items()}
        data_rows = _guard(sheet.iter_rows(min_row=2, max_col=width, values_only=True))
        numbered = (
            (number, _xlsx_cells(number, row, names_by_index, width))
            for number, row in enumerate(data_rows, start=2)
        )
        return ParsedUpload(_build_records(numbered, columns, max_rows), frozenset(columns))
    finally:
        workbook.close()


def normalize_headers(headers: list[str]) -> dict[str, int]:
    """Map canonical (lower-cased, trimmed) column names to their indices.

    Unknown columns are ignored. Raises ``ParseError`` on duplicate headers,
    on a missing ``iccid``, or when neither activation form is present.
    """
    columns: dict[str, int] = {}
    for index, raw in enumerate(headers):
        name = (raw or "").strip().lower()
        if name not in KNOWN_COLUMNS:
            continue
        if name in columns:
            raise ParseError(f"Column '{name}' appears more than once in the header row.")
        columns[name] = index

    missing = sorted(REQUIRED_COLUMNS - columns.keys())
    if missing:
        raise ParseError(f"Missing required column: {', '.join(missing)}.")

    has_full = ACTIVATION_FULL_COLUMN in columns
    has_split = all(c in columns for c in ACTIVATION_SPLIT_COLUMNS)
    if not (has_full or has_split):
        raise ParseError(
            "Missing activation columns: provide 'activation_code', "
            "or both 'smdp_address' and 'matching_id'."
        )
    return columns


def build_activation_code(smdp_address: str, matching_id: str) -> str:
    """Return ``LPA:1$<smdp_address>$<matching_id>``.

    The confirmation code is never included.
    """
    return f"{LPA_PREFIX}{smdp_address}${matching_id}"


# --- internals ----------------------------------------------------------------


# The line breaks of ``str.splitlines``, to split off the first line only.
_LINE_BREAK = re.compile("\r\n|[\n\r\v\f\x1c\x1d\x1e\x85  ]")


def _detect_delimiter(text: str) -> str:
    """Choose ``;`` or ``,`` by counting them in the header line."""
    header_line = _LINE_BREAK.split(text.lstrip("\r\n"), maxsplit=1)[0]
    return ";" if header_line.count(";") > header_line.count(",") else ","


def _too_wide(number: int) -> str:
    return (
        f"Row {thousands(number)} has more than {thousands(MAX_COLUMNS)} cells. "
        "Delete the extra columns and upload the file again."
    )


def _guard(rows: Iterable[tuple[object, ...]]) -> Iterator[tuple[object, ...]]:
    """Re-raise errors from openpyxl's lazy XML reading as a generic ``ParseError``."""
    iterator = iter(rows)
    while True:
        try:
            row = next(iterator)
        except StopIteration:
            return
        except Exception:
            raise ParseError(MSG_XLSX_CORRUPT) from None
        yield row


# --- XLSX package checks (before openpyxl) --------------------------------------


def _mb(size: int) -> str:
    return f"{thousands(size // (1024 * 1024))} MB"


def _check_archive(data: bytes, *, row_limit: int = MAX_ROWS + MAX_EMPTY_ROWS) -> None:
    """Refuse an XLSX package that would be costly to open (see the module docstring).

    ``row_limit``: rows per part, blank ones included (openpyxl reads every sheet when it
    loads, up to its ``<dimension>``, so the cap is needed before the first row is read).
    Raises ``ParseError``; an unreadable zip gets the "corrupt" message.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        raise ParseError(MSG_XLSX_CORRUPT) from None
    with archive:
        infos = archive.infolist()
        _check_sizes(infos)
        budget = _NodeBudget(XLSX_MAX_NODES)
        for info in infos:
            try:
                _scan_member(archive, info, budget, row_limit)
            except ParseError:
                raise
            except Exception:  # bad CRC, bad deflate data, encrypted or unsupported member
                raise ParseError(MSG_XLSX_CORRUPT) from None


def _check_sizes(infos: list[zipfile.ZipInfo]) -> None:
    if len(infos) > XLSX_MAX_MEMBERS:
        raise ParseError(
            f"The XLSX file has more than {thousands(XLSX_MAX_MEMBERS)} parts, "
            f"which no normal workbook needs. {MSG_XLSX_ADVICE}"
        )
    too_large = ParseError(
        f"The XLSX file is too large once unpacked (at most {_mb(XLSX_MAX_TOTAL_BYTES)} in "
        f"total and {_mb(XLSX_MAX_MEMBER_BYTES)} per part). {MSG_XLSX_ADVICE}"
    )
    total = 0
    for info in infos:
        size = info.file_size
        if size > XLSX_MAX_MEMBER_BYTES:
            raise too_large
        total += size
        if total > XLSX_MAX_TOTAL_BYTES:
            raise too_large
        if size > XLSX_RATIO_MIN_BYTES and size > XLSX_MAX_RATIO * max(info.compress_size, 1):
            raise ParseError(
                "The XLSX file is compressed unusually tightly and was refused as unsafe. "
                + MSG_XLSX_ADVICE
            )


class _NodeBudget:
    """What is left of the package's elements + 2 x attributes (``XLSX_MAX_NODES``)."""

    __slots__ = ("left",)

    def __init__(self, left: int) -> None:
        self.left = left


MSG_XLSX_TOO_COMPLEX = (
    "The XLSX file has too many cells or elements to read safely. Delete the columns and "
    "sheets you do not need, or upload the data as CSV."
)


def _too_many_sheet_rows(limit: int) -> str:
    return (
        f"A sheet in the workbook has more than {thousands(limit)} rows, counting empty ones. "
        "Delete the empty rows below your data, and sheets you do not need, and upload it again."
    )


MSG_XLSX_ROW_TOO_WIDE = (
    f"A row in the workbook has more than {thousands(MAX_COLUMNS)} cells. "
    "Delete the extra columns and upload the file again."
)
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_UTF8_BOM = b"\xef\xbb\xbf"
_XML_SPACE = b" \t\r\n"


def _scan_member(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, budget: _NodeBudget, row_limit: int
) -> None:
    """Stream one member through expat if it looks like XML (see ``_check_archive``).

    Members that do not start with ``<`` (after a BOM and whitespace) are not XML
    (images, for example) and are skipped. A member expat cannot parse is left to
    openpyxl, which stops at the same point if it reads it.
    """
    if info.is_dir() or info.file_size == 0:
        return
    with archive.open(info) as source:
        head = b""
        chunk = b""
        while True:  # find the first meaningful bytes
            chunk = source.read(_SCAN_CHUNK_BYTES)
            if not chunk:
                return  # empty or whitespace only
            head += chunk
            content = head.removeprefix(_UTF8_BOM).lstrip(_XML_SPACE)
            if content or head.startswith(_UTF16_BOMS):
                break
        if not (head.startswith(_UTF16_BOMS) or content.startswith(b"<")):
            return
        scanner = _XmlScanner(budget, row_limit)
        try:
            scanner.feed(head)
            while chunk := source.read(_SCAN_CHUNK_BYTES):
                scanner.feed(chunk)
            scanner.close()
        except expat.ExpatError:
            return


class _DoctypeFound(Exception):
    pass


class _XmlScanner:
    """Counts elements and attributes, rows, and cells per row, without building a tree."""

    def __init__(self, budget: _NodeBudget, row_limit: int) -> None:
        self.budget = budget
        self.rows_left = self.row_limit = row_limit
        self.member_left = XLSX_MAX_MEMBER_NODES
        self.depth = 0
        self.row_depth = -2  # depth of the open <row>, if any
        self.cells = 0
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.ordered_attributes = True  # attributes as a flat [name, value, ...] list
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.StartDoctypeDeclHandler = self._refuse
        parser.EntityDeclHandler = self._refuse
        self.parser = parser

    def feed(self, data: bytes) -> None:
        self._parse(data, False)

    def close(self) -> None:
        self._parse(b"", True)

    def _parse(self, data: bytes, final: bool) -> None:
        try:
            self.parser.Parse(data, final)
        except _DoctypeFound:
            raise ParseError(MSG_XLSX_CORRUPT) from None  # defusedxml refuses them too

    def _refuse(self, *args: object) -> None:
        raise _DoctypeFound

    def _start(self, name: str, attributes: list[str]) -> None:
        cost = 1 + len(attributes)  # one element + two per attribute (name and value)
        self.member_left -= cost
        self.budget.left -= cost
        if self.member_left < 0 or self.budget.left < 0:
            raise ParseError(MSG_XLSX_TOO_COMPLEX)
        self.depth += 1
        local = name.rpartition(" ")[2]
        if local == "row":
            self.rows_left -= 1
            if self.rows_left < 0:
                raise ParseError(_too_many_sheet_rows(self.row_limit))
            self.row_depth = self.depth
            self.cells = 0
        elif local == "c" and self.depth == self.row_depth + 1:
            self.cells += 1
            if self.cells > MAX_COLUMNS:
                raise ParseError(MSG_XLSX_ROW_TOO_WIDE)

    def _end(self, name: str) -> None:
        if self.depth == self.row_depth:
            self.row_depth = -2
        self.depth -= 1


def _xlsx_cells(
    number: int, row: Sequence[object], names_by_index: dict[int, str], width: int
) -> list[Cell]:
    """Return a positional row of trimmed text cells; unknown columns are ``None``.

    Identifier columns must hold text: anything else raises ``ParseError`` naming
    the row and column (never the value).
    """
    out: list[Cell] = [None] * width
    for index, name in names_by_index.items():
        value = row[index] if index < len(row) else None
        if value is None or isinstance(value, str):
            out[index] = _trim(value)
        elif name in IDENTIFIER_COLUMNS:
            raise ParseError(
                f"Row {thousands(number)}, column '{name}': the cell is stored as a number "
                "or date, not text. Format the column as Text and re-enter the values."
            )
        else:
            out[index] = _trim(str(value))
    return out


def _trim(value: str | None) -> Cell:
    """Strip whitespace; empty strings become ``None``."""
    if value is None:
        return None
    value = value.strip()
    return value or None


def _build_records(
    rows: Iterable[tuple[int, list[Cell]]], columns: dict[str, int], max_rows: int | None = None
) -> list[EsimRecord]:
    """Turn trimmed rows into records, skipping blank rows and enforcing ``max_rows``
    (``MAX_ROWS`` when ``None``).

    A row is blank when every known column is empty; values in unknown columns
    are ignored, so CSV and XLSX skip exactly the same rows.

    Every row read counts towards ``limit + MAX_EMPTY_ROWS``, blank ones included (and
    the empty rows openpyxl yields for skipped row numbers), so blank rows cannot make
    reading take long. A known column's cell over ``MAX_CELL_CHARS`` is refused.
    """
    limit = MAX_ROWS if max_rows is None else max_rows
    scan_limit = limit + MAX_EMPTY_ROWS
    indices = tuple(columns.values())
    records: list[EsimRecord] = []
    for number, cells in rows:
        if number - 1 > scan_limit:  # row 1 is the header
            raise ParseError(
                f"The file has more than {thousands(scan_limit)} rows, counting empty ones. "
                "Delete the empty rows below your data and upload it again."
            )
        if all(i >= len(cells) or cells[i] is None for i in indices):
            continue
        if len(records) >= limit:
            raise ParseError(
                f"Too many rows: the limit is {thousands(limit)} data rows per upload."
            )
        _check_cell_lengths(number, cells, columns)
        records.append(_build_record(number, cells, columns))
    return records


def _check_cell_lengths(number: int, cells: list[Cell], columns: dict[str, int]) -> None:
    """``ParseError`` naming the row and column (never the value) for a cell that is
    longer than ``MAX_CELL_CHARS``."""
    for name, index in columns.items():
        value = cells[index] if index < len(cells) else None
        if value is not None and len(value) > MAX_CELL_CHARS:
            raise ParseError(
                f"Row {thousands(number)}, column '{name}': the cell is longer than "
                f"{thousands(MAX_CELL_CHARS)} characters."
            )


def _build_record(number: int, cells: list[Cell], columns: dict[str, int]) -> EsimRecord:
    def get(name: str) -> Cell:
        index = columns.get(name)
        if index is None or index >= len(cells):
            return None
        return cells[index]

    msisdn = get("msisdn")
    if msisdn is not None:
        msisdn = _MSISDN_SEPARATORS.sub("", msisdn) or None

    return EsimRecord(
        row_number=number,
        iccid=get("iccid") or "",
        activation_code=_activation_code(get),
        confirmation_code=get("confirmation_code"),
        imsi=get("imsi"),
        msisdn=msisdn,
        customer_name=get("customer_name"),
        plan_name=get("plan_name"),
        email=_normalize_email(get(EMAIL_COLUMN)),
    )


def _normalize_email(value: Cell) -> Cell:
    """Lower-case the domain (the part after the last ``@``); the local part is kept as is."""
    if value is None:
        return None
    local, at, domain = value.rpartition("@")
    return f"{local}{at}{domain.lower()}" if at else value


def _activation_code(get: Callable[[str], Cell]) -> str:
    """Full code wins; otherwise build from the split pair; otherwise ``""``.

    An empty result is left for the validator to report as missing.
    """
    full = get(ACTIVATION_FULL_COLUMN)
    if full:
        if full[: len(LPA_PREFIX)].lower() == LPA_PREFIX.lower():
            full = LPA_PREFIX + full[len(LPA_PREFIX) :]
        return full
    smdp_address, matching_id = (get(c) for c in ACTIVATION_SPLIT_COLUMNS)
    if smdp_address or matching_id:
        return build_activation_code(smdp_address or "", matching_id or "")
    return ""
