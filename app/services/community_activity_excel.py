"""Read only the editable rows of a Comunidad activity template."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from io import BytesIO
import re
import struct
from zipfile import BadZipFile, ZipFile
import zlib

from itsdangerous import BadData, URLSafeSerializer
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.core.config import require_session_secret
from app.models.community import CPFiscalYear, CPProgram
from app.services.community_activity_template import (
    FIRST_ROW, HEADER_ROW, HEADERS, MAX_ROWS, SHEET_NAME, build_activity_template,
)

MAX_BYTES = 2 * 1024 * 1024
_WRONG_TEMPLATE = "La plantilla no corresponde al programa y año fiscal seleccionados o fue modificada. Descargue otra plantilla."


class WorkbookError(ValueError):
    """A workbook-level error safe to show to the person importing."""


@dataclass(frozen=True)
class ImportTarget:
    program_id: int
    fiscal_year_id: int
    program_label: str
    year_label: str
    start: str
    end: str
    filename: str

    @classmethod
    def for_program(cls, program: CPProgram, year: CPFiscalYear):
        name = re.sub(r"[^A-Za-z0-9_-]", "_", f"Actividades_{program.code}_{year.code}")
        return cls(program.program_id, year.fiscal_year_id, f"{program.code} · {program.name}",
                   f"{year.code} · {year.display_name}", year.start_date.isoformat(), year.end_date.isoformat(),
                   f"{name}.xlsx")

    @property
    def identity(self):
        return [self.program_id, self.fiscal_year_id, self.program_label, self.year_label, self.start, self.end]


def _template_signer():
    return URLSafeSerializer(require_session_secret(), salt="community-activity-template-v1")


def download_template(target: ImportTarget, today: date) -> bytes:
    binding = _template_signer().dumps([target.identity, today.strftime("%d/%m/%Y")])
    return build_activity_template(program_label=target.program_label, year_label=target.year_label,
                                   download_date=today, binding=binding)


@dataclass
class ImportRow:
    number: int
    values: list[str]
    errors: list[str] = field(default_factory=list)
    action: str = "error"
    activity_id: int | None = None
    goals: dict = field(default_factory=dict)
    detail: bool = False


def _check_archive(stream: BytesIO) -> None:
    with ZipFile(stream) as archive:
        entries = archive.infolist()
        if len(entries) > 150 or sum(entry.file_size for entry in entries) > 12 * 1024 * 1024:
            raise WorkbookError("El contenido del Excel es demasiado grande. Use la plantilla sin archivos adjuntos.")
        for entry in entries:
            name = entry.filename.lower()
            if (entry.flag_bits & 1 or name.endswith(".bin") or name.startswith(("xl/externallinks/", "xl/embeddings/"))):
                raise WorkbookError("Use un Excel sin contraseña, macros, objetos incrustados ni vínculos externos.")
            if name.endswith((".xml", ".rels")) and b"<!DOCTYPE" in archive.read(entry).replace(b"\x00", b""):
                raise WorkbookError("El archivo contiene elementos no permitidos. Use la plantilla original.")
    stream.seek(0)


def _check_header(header, target: ImportTarget) -> None:
    if tuple(header[HEADER_ROW - 1][:len(HEADERS)]) != HEADERS:
        raise WorkbookError("No se reconocen las columnas de actividades. Conserve los encabezados y su orden.")
    if header[1][1] != target.program_label or header[2][1] != target.year_label:
        raise WorkbookError(_WRONG_TEMPLATE)
    try:
        binding = _template_signer().loads(str(header[0][8]))
    except BadData as exc:
        raise WorkbookError(_WRONG_TEMPLATE) from exc
    if binding != [target.identity, header[3][1]]:
        raise WorkbookError(_WRONG_TEMPLATE)


def _read_row(number, cells) -> ImportRow | None:
    values, errors = [], []
    for index, (label, cell) in enumerate(zip(HEADERS, cells)):
        value = cell.value
        if cell.data_type in ("f", "e"):
            errors.append(f"{label} contiene una fórmula o un error de Excel. Pegue solo valores.")
            value = None
        elif isinstance(value, float) and value.is_integer():
            value = int(value)
        if value is not None and type(value) not in (str, int):
            errors.append(f"Revise el formato de {label}.")
            value = None
        text = str(value).strip() if value is not None else ""
        if index == 0 and isinstance(value, int):
            # Excel may already have rounded a pasted number or padded it for display.
            if len(str(abs(value))) > 15 or cell.number_format not in ("General", "@", "0"):
                errors.append("Pegue el código como texto para conservar todos los dígitos y ceros iniciales.")
        if len(text) > 255 or re.search(r"_x00(?:0[0-8bcef]|1[0-9a-f])_", text, re.I):
            errors.append(f"Revise la longitud o los caracteres de {label}.")
            text = text[:255]
        values.append(text)
    values.extend([""] * (len(HEADERS) - len(values)))
    if any(cell.value is not None for cell in cells[len(HEADERS):]):
        errors.append("Hay datos fuera de las columnas A a G.")
    return ImportRow(number, values, errors) if errors or any(values) else None


def read_activity_rows(content: bytes, target: ImportTarget) -> list[ImportRow]:
    if len(content) > MAX_BYTES:
        raise WorkbookError("El archivo supera los 2 MB. Divida las actividades en varias plantillas.")
    stream = BytesIO(content)
    rows = []
    try:
        _check_archive(stream)
        book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
        try:
            if book.sheetnames != [SHEET_NAME] or len(book.worksheets) != 1:
                raise WorkbookError("Conserve únicamente la hoja «Actividades» de la plantilla.")
            sheet = book.worksheets[0]
            # Do not trust cached dimensions after a user pasted rows in Excel.
            sheet.reset_dimensions()
            header = list(sheet.iter_rows(max_row=HEADER_ROW, max_col=9, values_only=True))
            if len(header) != HEADER_ROW:
                raise WorkbookError(_WRONG_TEMPLATE)
            _check_header(header, target)
            for number, cells in enumerate(sheet.iter_rows(min_row=FIRST_ROW), FIRST_ROW):
                if number >= FIRST_ROW + MAX_ROWS:
                    raise WorkbookError(f"Solo se permiten {MAX_ROWS} filas por archivo, a partir de la fila {FIRST_ROW}.")
                row = _read_row(number, cells)
                if row is not None:
                    rows.append(row)
        finally:
            book.close()
    except WorkbookError:
        raise
    except (BadZipFile, InvalidFileException, KeyError, ValueError, TypeError, IndexError, OSError,
            SyntaxError, AttributeError, OverflowError, EOFError, RuntimeError, struct.error, zlib.error) as exc:
        # Different Excel/ZIP/XML readers raise different errors for a damaged upload.
        raise WorkbookError("No se pudo leer el archivo. Use la plantilla de Excel (.xlsx) descargada de Comunidad.") from exc
    if not rows:
        raise WorkbookError(f"La plantilla no contiene actividades. Complete los datos desde la fila {FIRST_ROW}.")
    return rows
