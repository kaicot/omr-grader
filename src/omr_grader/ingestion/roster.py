"""Import policy for the optional student roster workbook.

Teachers bring rosters from many places, so the student ID and name columns are found by their
headers, or by what they hold when a header is unknown or missing.  A guess is made only when
exactly one column fits; anything else is refused with the place to fix.
"""

from __future__ import annotations

import contextlib
import re
import unicodedata
from collections.abc import Callable, Container, Sequence
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from omr_grader.domain.enums import RosterRowStatus, RosterSnapshotKind
from omr_grader.domain.errors import Err, ErrorInfo, Ok, Result
from omr_grader.domain.models import SCHEMA_VERSION, RosterEntry, RosterSnapshot
from omr_grader.workbooks.schemas import sheet_extent, validate_opc_relationships

NORMALIZATION_VERSION = "roster-xlsx-v2"
# The sample's headers.  A roster needs only the last two, in any order and place.
ROSTER_HEADERS = ("연번", "학번", "이름")
# Accepted spellings, the usual one first: when a sheet has both, the first wins.
_ID_HEADERS = ("학번", "학생번호", "아이디", "id", "학번(id)", "studentid")
_NAME_HEADERS = ("이름", "성명", "학생명", "학생이름", "한글이름", "성명(한글)", "name")
_SERIAL_HEADERS = ("연번", "번호", "순번", "no", "no.")
# Eight digits that are not student IDs: 생년월일 20050101 would pass for one.
_NOT_AN_ID = re.compile("생년|생일|일자|날짜|입학일|전화|연락|휴대|핸드폰|birth|date|phone")
_HEADER_ROWS = 10
MAX_COLUMNS = 60
_KOREAN_NAME = re.compile(r"[가-힣]{2,5}")
MAX_PACKAGE_BYTES = 16 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_PACKAGE_MEMBERS = 2_000
MAX_ROWS = 100_000
MAX_RELATIONSHIP_BYTES = 1024 * 1024


def _error(code: str, field: str | None = None) -> ErrorInfo:
    return ErrorInfo(code, f"error.{code.lower()}", field)


def _has_external_relationship(package: ZipFile, member: ZipInfo) -> Result[bool]:
    if member.file_size > MAX_RELATIONSHIP_BYTES:
        return Err((_error("XLSX_PACKAGE_QUOTA", "path"),))
    payload = package.read(member)
    if len(payload) > MAX_RELATIONSHIP_BYTES:
        return Err((_error("XLSX_PACKAGE_QUOTA", "path"),))
    return validate_opc_relationships(payload)


def _read_package(path: str) -> Result[tuple[bytes, str]]:
    try:
        data = Path(path).read_bytes()
    except OSError:
        return Err((_error("XLSX_READ_FAILED", "path"),))
    if not data or len(data) > MAX_PACKAGE_BYTES:
        return Err((_error("XLSX_PACKAGE_QUOTA", "path"),))
    try:
        with ZipFile(BytesIO(data)) as package:
            members = package.infolist()
            if any(
                item.flag_bits & 0x1 or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                for item in members
            ):
                return Err((_error("XLSX_INVALID_PACKAGE", "path"),))
            if (
                len(members) > MAX_PACKAGE_MEMBERS
                or sum(item.file_size for item in members) > MAX_UNCOMPRESSED_BYTES
            ):
                return Err((_error("XLSX_PACKAGE_QUOTA", "path"),))
            names = {item.filename.lower() for item in members}
            for item in members:
                if not item.filename.lower().endswith(".rels"):
                    continue
                external_relationship = _has_external_relationship(package, item)
                if isinstance(external_relationship, Err):
                    return external_relationship
                if external_relationship.value:
                    return Err((_error("XLSX_FORBIDDEN_FEATURE", "path"),))
    except (BadZipFile, NotImplementedError, RuntimeError):
        return Err((_error("XLSX_INVALID_PACKAGE", "path"),))
    forbidden = (
        "vbaProject.bin".lower(),
        "encryptioninfo",
        "encryptedpackage",
        "externalLinks/".lower(),
        "connections",
        "oleobject",
        "dde",
        "activex",
    )
    if any(any(token in name for token in forbidden) for name in names):
        return Err((_error("XLSX_FORBIDDEN_FEATURE", "path"),))
    return Ok((data, sha256(data).hexdigest()))


def _cell_text(cell: object, field: str, *, allow_blank: bool = False) -> Result[str]:
    value = getattr(cell, "value", None)
    data_type = getattr(cell, "data_type", None)
    if data_type == "f":
        return Err((_error("XLSX_FORMULA_FORBIDDEN", field),))
    if value is None and allow_blank:
        return Ok("")
    if data_type not in {"s", "inlineStr"} or type(value) is not str:
        return Err((_error("XLSX_CELL_TYPE", field),))
    return Ok(value)


def _number_text(value: object) -> str | None:
    """An Excel number as the digits a teacher typed: 22420001 or 22420001.0 -> '22420001'.

    Booleans and fractions are not numbers here.  Leading zeros are already lost in a number
    cell, so a short result is reported as an invalid ID instead of being padded.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return None


def _id_text(cell: object, field: str) -> Result[str]:
    """학번 accepts text, a whole number (Excel's default for typed digits) or blank."""
    value = getattr(cell, "value", None)
    if getattr(cell, "data_type", None) == "f":
        return Err((_error("XLSX_FORMULA_FORBIDDEN", field),))
    if value is None:
        return Ok("")
    number = _number_text(value)
    if number is not None:
        return Ok(number)
    return _cell_text(cell, field)


@dataclass(frozen=True, slots=True)
class RosterColumns:
    """Where a roster keeps its student IDs and names (zero-based columns)."""

    first_row: int  # the first row of students, one-based
    student_id: int
    name: int
    serial: int | None = None

    @property
    def id_letter(self) -> str:
        return get_column_letter(self.student_id + 1)

    @property
    def name_letter(self) -> str:
        return get_column_letter(self.name + 1)


@dataclass(frozen=True, slots=True)
class RosterPreview:
    """What a chosen roster was read as, for the teacher to check at a glance."""

    students: int
    columns: RosterColumns
    # Row numbers that share a student ID, one group per ID, in row order.
    duplicate_rows: tuple[tuple[int, ...], ...]
    # Rows whose student ID is not eight digits.
    invalid_rows: tuple[int, ...]


def _clean(value: object) -> str:
    """Cell text without the spaces around it; a formula or another type gives ``""``."""
    return value.strip() if type(value) is str else ""


def _header(value: object) -> str:
    return "".join(unicodedata.normalize("NFC", _clean(value)).split()).casefold()


def _header_column(headers: Sequence[str], accepted: Sequence[str]) -> int | None | Err:
    """The column of the first accepted spelling found; ``Err`` when two columns carry it."""
    for spelling in accepted:
        found = [index for index, header in enumerate(headers) if header == spelling]
        if len(found) > 1:
            letters = ",".join(get_column_letter(index + 1) for index in found)
            return Err((_error("ROSTER_COLUMNS_AMBIGUOUS", letters),))
        if found:
            return found[0]
    return None


def _is_id(value: object) -> bool:
    text = _number_text(value) or _clean(value)
    return len(text) == 8 and text.isascii() and text.isdigit()


def _only_column(
    rows: Sequence[Sequence[object]], fits: Callable[[object], bool], skipped: Container[int | None]
) -> int | None:
    """The one column whose filled cells all fit, or ``None`` when none or several do."""
    found = []
    for index in range(max((len(row) for row in rows), default=0)):
        values = [row[index] for row in rows if index < len(row) and row[index] not in (None, "")]
        if index not in skipped and values and all(fits(value) for value in values):
            found.append(index)
    return found[0] if len(found) == 1 else None


def _find_columns(rows: Sequence[Sequence[object]]) -> Result[RosterColumns]:
    """Locate 학번 and 이름 by header, or by content where a header is unknown or missing."""

    def is_name(value: object) -> bool:
        return _KOREAN_NAME.fullmatch(_clean(value)) is not None

    best: tuple[int, int | None, int | None, int | None] | None = None
    for number, row in enumerate(rows[:_HEADER_ROWS], 1):
        headers = [_header(value) for value in row]
        columns: list[int | None] = []
        for accepted in (_ID_HEADERS, _NAME_HEADERS, _SERIAL_HEADERS):
            column = _header_column(headers, accepted)
            if isinstance(column, Err):
                return column
            columns.append(column)
        student_id, name, serial = columns
        if student_id is not None and name is not None:
            best = (number, student_id, name, serial)
            break
        if best is None and (student_id is not None or name is not None):
            best = (number, student_id, name, serial)
    if best is None:
        header_row, student_id, name, serial = 0, None, None, None
    else:
        header_row, student_id, name, serial = best
    below = rows[header_row:]
    headers = [_header(value) for value in rows[header_row - 1]] if header_row else []
    if student_id is None:
        other = {index for index, header in enumerate(headers) if _NOT_AN_ID.search(header)}
        student_id = _only_column(below, _is_id, {name, serial, *other})
    if name is None:
        name = _only_column(below, is_name, {student_id, serial})
    if student_id is None or name is None:
        missing = "학번" if student_id is None else "이름"
        return Err((_error("XLSX_HEADERS_INVALID", missing),))
    return Ok(RosterColumns(header_row + 1, student_id, name, serial))


def preview_roster(path: str) -> Result[RosterPreview]:
    """Read a chosen roster now, so a problem shows before the scan runs."""
    try:
        workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            sheet_name = workbook.sheetnames[0] if workbook.sheetnames else ""
        finally:
            workbook.close()
        read = _read_roster(path, sheet_name)
    except Exception:  # noqa: BLE001 - untrusted input; report, never crash
        return Err((_error("XLSX_INVALID_WORKBOOK", "path"),))
    if isinstance(read, Err):
        return read
    snapshot, columns = read.value
    groups: dict[str, list[int]] = {}
    for entry in snapshot.rows:
        if entry.student_id is not None and RosterRowStatus.DUPLICATE_ID.value in entry.issues:
            groups.setdefault(entry.student_id, []).append(entry.source_row_number)
    return Ok(
        RosterPreview(
            len({entry.student_id for entry in snapshot.rows if entry.student_id is not None}),
            columns,
            tuple(sorted(tuple(sorted(rows)) for rows in groups.values())),
            tuple(
                entry.source_row_number
                for entry in snapshot.rows
                if entry.student_id is None and (entry.raw_student_id or entry.name)
            ),
        )
    )


def import_roster(path: str, sheet_name: str) -> Result[RosterSnapshot]:
    """Read a roster as immutable source data; invalid workbooks are never normalized."""
    read = _read_roster(path, sheet_name)
    return read if isinstance(read, Err) else Ok(read.value[0])


def _read_roster(path: str, sheet_name: str) -> Result[tuple[RosterSnapshot, RosterColumns]]:
    package = _read_package(path)
    if isinstance(package, Err):
        return package
    data, digest = package.value
    workbook = None
    try:
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except (BadZipFile, InvalidFileException, OSError):
        return Err((_error("XLSX_INVALID_WORKBOOK", "path"),))
    try:
        if sheet_name not in workbook.sheetnames:
            return Err((_error("XLSX_SHEET_NOT_FOUND", "sheet_name"),))
        sheet = workbook[sheet_name]
        rows, _ = sheet_extent(sheet)
        if rows > MAX_ROWS:
            return Err((_error("XLSX_DIMENSION_QUOTA", "sheet_name"),))
        cells = [tuple(row) for row in sheet.iter_rows(min_row=1, max_col=MAX_COLUMNS)]
        located = _find_columns(
            [
                [None if cell.data_type == "f" else cell.value for cell in row]
                for row in cells
            ]
        )
        if isinstance(located, Err):
            return located
        columns = located.value
        raw_rows: list[tuple[int, int, str, str]] = []
        for ordinal, row in enumerate(cells[columns.first_row - 1 :]):
            row_number = columns.first_row + ordinal
            id_cell = row[columns.student_id] if columns.student_id < len(row) else None
            name_cell = row[columns.name] if columns.name < len(row) else None
            serial_cell = (
                row[columns.serial]
                if columns.serial is not None and columns.serial < len(row)
                else None
            )
            # A formula elsewhere is nobody's ID; one here could show another value than Excel.
            parsed_id = _id_text(id_cell, f"{columns.id_letter}{row_number}")
            if isinstance(parsed_id, Err):
                return parsed_id
            parsed_name = _cell_text(
                name_cell, f"{columns.name_letter}{row_number}", allow_blank=True
            )
            if isinstance(parsed_name, Err):
                return parsed_name
            student_id, name = parsed_id.value.strip(), parsed_name.value.strip()
            serial = getattr(serial_cell, "value", None)
            if not student_id and not name and serial in (None, ""):
                continue
            raw_rows.append((ordinal, row_number, student_id, name))
    finally:
        if workbook is not None:
            with contextlib.suppress(OSError):
                workbook.close()

    groups: dict[str, list[tuple[int, int, str, str]]] = {}
    for record in raw_rows:
        if len(record[2]) == 8 and record[2].isdigit():
            groups.setdefault(record[2], []).append(record)
    entries: list[RosterEntry] = []
    for ordinal, row_number, raw_id, name in raw_rows:
        effective_student_id = (
            raw_id if len(raw_id) == 8 and raw_id.isascii() and raw_id.isdigit() else None
        )
        issues: list[str] = []
        if effective_student_id is None:
            issues.append(RosterRowStatus.INVALID_ID.value)
        else:
            group = groups[effective_student_id]
            if len(group) > 1:
                issues.append(RosterRowStatus.DUPLICATE_ID.value)
            if len({item[3] for item in group}) > 1:
                issues.append(RosterRowStatus.NAME_CONFLICT.value)
        ordered = tuple(sorted(issues))
        status = next(
            (
                item
                for item in (
                    RosterRowStatus.INVALID_ID,
                    RosterRowStatus.DUPLICATE_ID,
                    RosterRowStatus.NAME_CONFLICT,
                )
                if item.value in ordered
            ),
            RosterRowStatus.NORMAL,
        )
        row_id = sha256(f"{digest}:{sheet_name}:{row_number}".encode()).hexdigest()
        entries.append(
            RosterEntry(
                row_id,
                row_number,
                ordinal,
                raw_id,
                effective_student_id,
                name,
                status,
                ordered,
            )
        )
    snapshot = RosterSnapshot(
        SCHEMA_VERSION,
        RosterSnapshotKind.WORKBOOK,
        Path(path).name,
        digest,
        sheet_name,
        NORMALIZATION_VERSION,
        tuple(entries),
        (),
    )
    return Ok((snapshot, columns))


_WITHOUT = " 명단 없이도 인식할 수 있습니다."
_UNREADABLE = (
    "명단 파일을 읽지 못했습니다. Excel로 열어 다시 저장한 뒤 시도하세요. 명단 없이도 인식할 수 있습니다."
)


def roster_reason(code: str, field: str | None) -> str:
    """Say what is wrong with the roster, and where, in the teacher's terms."""
    where = field if field and re.fullmatch(r"[A-Z]{1,3}[0-9]+", field) else ""
    if code == "XLSX_CELL_TYPE" and where:
        return (
            f"명단 {where} 칸을 읽지 못했습니다. 학번은 숫자나 글자로, 이름은 글자로 적어 주세요."
            + _WITHOUT
        )
    if code == "XLSX_FORMULA_FORBIDDEN":
        place = f"명단 {where} 칸" if where else "명단의 학번이나 이름 칸"
        return f"{place}에 수식이 있습니다. 수식을 값으로 바꿔 저장한 뒤 다시 고르세요." + _WITHOUT
    if code == "XLSX_HEADERS_INVALID":
        missing = field if field in ("학번", "이름") else "학번"
        return (
            f"명단 첫 시트에서 '{missing}' 열을 찾지 못했습니다. 위쪽 {_HEADER_ROWS}줄 안에 '학번'과 '이름'"
            " 제목이 있는지 확인하고 다시 고르세요." + _WITHOUT
        )
    if code == "ROSTER_COLUMNS_AMBIGUOUS":
        return (
            f"명단에 같은 제목의 열이 둘 이상 있습니다({field}열). 쓰지 않을 열을 지우고 다시 고르세요."
            + _WITHOUT
        )
    if code == "XLSX_DIMENSION_QUOTA":
        return f"명단 첫 시트가 너무 깁니다({MAX_ROWS:,}줄까지)." + _WITHOUT
    return _UNREADABLE


validate_roster_workbook = import_roster
