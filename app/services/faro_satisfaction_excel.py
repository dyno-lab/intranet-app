"""Read the Faro satisfaction form export and keep only aggregate response counts."""

from __future__ import annotations

import re
import struct
import unicodedata
import zlib
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


class SatisfactionImportError(ValueError):
    """A validation issue that can be shown to the person importing the workbook."""


_FIRST_SERVICE_DATE = date(2023, 1, 1)
_MAX_EXPANDED_BYTES = 128 * 1024 * 1024
_SITES = (
    "Arístides Chavier", "Bella Vista", "Brisas del Mar", "Columbus Landing", "El Carmen",
    "Ernesto Ramos Antonini", "Fernando Calimano", "Jardines de Guamaní", "Jardines de Montellano",
    "Juan Ponce de León", "La Ceiba", "Leonardo Santiago", "Luis Muñoz Morales",
    "Manuel Hernández Rosa", "Pedro J. Rosaly", "Ponce Housing", "Rafael Hernández",
    "Rafael López Nussa", "San Antonio Carioca", "Valles de Guayama", "Villa del Parque",
    "Villa Elena", "Más de un residencial", "Por validar", "Sin informar",
)
_AREAS = (
    "Educación", "Salud y bienestar", "Salud y bienestar para el adulto mayor",
    "Arte, cultura y recreación", "Autosuficiencia económica (vocacional)", "Servicios recreativos",
)
_AGES = ("5-12 años", "13-18 años", "19-59 años", "60 años o más", "Más de un rango", "Sin informar")
_AREA_LABELS = (
    ("Servicios Educativos",),
    ("Servicios de Salud y Bienestar",),
    ("Servicios de Salud y Bienestar para el Adulto Mayor",),
    ("Servicios de Arte,Cultura y Recreación",),
    ("Servicios Autosuficiencia Económica (Vocacional)", "Servicios de Autosuficiencia Económica (Vocacional)"),
    ("Servicios Recreativos",),
)

_HEADERS = {
    0: ("Timestamp", "Marca temporal"),
    1: ("Residencial",),
    2: ("", "Fecha", "Fecha del servicio", "Fecha de servicio", "Fecha de la actividad"),
    3: ("¿Cuál fue el tema ofrecido en la actividad?", "Tema", "Tema de la actividad", "Tema ofrecido"),
    4: ("Áreas de Servicios del Programa Faro de Esperanza",),
    5: ("Cómo me sentí con el servicio recibido",),
    6: ("Qué tan satisfecho estas con el personal que brindo el servicio",),
    7: ("Cómo calificarias tu experiencia general con nuestros servicios",),
    9: ("Edad",),
}


def _key(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    unaccented = "".join(letter for letter in text if not unicodedata.combining(letter))
    return " ".join(re.findall(r"[a-z0-9]+", unaccented))


_SITE_INDEX = {_key(label): index for index, label in enumerate(_SITES[:-3])}
_SITE_INDEX["manuel hernandez"] = _SITES.index("Manuel Hernández Rosa")
_SITE_INDEX["rafael looez nussa"] = _SITES.index("Rafael López Nussa")
_AREA_INDEX = {_key(label): index for index, labels in enumerate(_AREA_LABELS) for label in labels}
_AGE_INDEX = {_key(label): index for index, label in enumerate(_AGES[:4])}
_RATING_INDEX = {"satisfecho": 0, "poco satisfecho": 1, "no estoy satisfecho": 2}


def _site(value: object) -> int:
    if not _key(value):
        return _SITES.index("Sin informar")
    parts = [_key(part) for part in str(value).split(",")]
    if any(part not in _SITE_INDEX for part in parts):
        return _SITES.index("Por validar")
    indices = {_SITE_INDEX[part] for part in parts}
    return indices.pop() if len(indices) == 1 else _SITES.index("Más de un residencial")


def _area_mask(value: object, row_number: int) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    # Google Forms joins checkbox answers with commas, also used inside the arts label.
    options = re.split(r",\s*(?=servicios\b)", str(value or ""), flags=re.IGNORECASE)
    mask = 0
    for option in options:
        index = _AREA_INDEX.get(_key(option))
        if index is None:
            raise SatisfactionImportError(f"Fila {row_number}, columna E: área de servicio desconocida.")
        mask |= 1 << index
    return mask


def _age(value: object, row_number: int) -> int:
    if not _key(value):
        return _AGES.index("Sin informar")
    entries = {_AGE_INDEX.get(_key(part)) for part in str(value).split(",")}
    if None in entries:
        raise SatisfactionImportError(f"Fila {row_number}, columna J: grupo de edad desconocido.")
    return entries.pop() if len(entries) == 1 else _AGES.index("Más de un rango")


def _calendar_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    # US format of this form's export. A four-digit year is required.
    for pattern in ("%m/%d/%Y", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def _validate_container(stream: BinaryIO) -> None:
    stream.seek(0)
    with ZipFile(stream) as archive:
        entries = archive.infolist()
        if len(entries) > 2000 or sum(item.file_size for item in entries) > _MAX_EXPANDED_BYTES:
            raise SatisfactionImportError("El contenido descomprimido del Excel excede el límite de importación.")
        if any(entry.flag_bits & 1 for entry in entries):
            raise SatisfactionImportError("Guarde una copia del Excel sin contraseña antes de importarla.")
    stream.seek(0)


@lru_cache(maxsize=1)
def _reviewed_topics() -> dict[str, str]:
    # Only these reviewed activity titles may appear verbatim in the report.
    catalog = Path(__file__).with_name("faro_satisfaction_topics.txt")
    return {_key(label): label for label in catalog.read_text(encoding="utf-8").splitlines() if label}


def _topic_key(value: object) -> str:
    topic = _key(value)
    if topic in {"", "n a", "na", "ninguno", "ninguna", "no aplica", "sin informar",
                 "no informado", "sin especificar", "sin tema"}:
        return ""
    if re.fullmatch(r"[0-9 ]+|[1-4] *[a-g](?: *[0-9]+)?", topic):
        return ""
    return "tutorias" if topic == "tutoria" else topic


def _topic_summary(counts: Counter) -> dict:
    reviewed = _reviewed_topics()
    frequencies = Counter()
    for (*_, topic), count in counts.items():
        frequencies[topic] += count
    named = sorted(topic for topic in frequencies if topic in reviewed)
    # Stable within this import. No raw free text or content-derived hashes are published.
    unnamed = sorted((topic for topic in frequencies if topic not in reviewed),
                     key=lambda topic: (-frequencies[topic], topic))
    indices = {topic: i for i, topic in enumerate(named + unnamed)}
    labels = [reviewed[topic] for topic in named]
    labels.extend(f"Tema por revisar {n:03d}" for n in range(1, len(unnamed) + 1))
    rows = sorted([*dimensions, indices[topic], n] for (*dimensions, topic), n in counts.items())
    return {"topics": labels, "topic_review_from": len(named), "topic_counts": rows}


def _pack_cell(key: tuple, counters: list[int]) -> list:
    ratings = counters[:9]
    submissions = counters[9]
    cell = [*key, *ratings]
    # Complete cells imply the number of submissions through any question.
    if sum(ratings) < 3 * submissions:
        cell.append(submissions)
    return cell


def _aggregate(rows, imported_at: datetime) -> dict:
    header = next(rows, ())
    if len(header) < 10 or any(_key(header[i]) not in {_key(x) for x in variants} for i, variants in _HEADERS.items()):
        raise SatisfactionImportError("Los encabezados no corresponden a la encuesta de satisfacción de Faro.")

    # Three ratings for each of F, G and H, followed by the submission count.
    cells = defaultdict(lambda: [0] * 10)
    topic_counts = Counter()
    total = pending = 0
    latest_submission = None
    for line, row in enumerate(rows, start=2):
        if all(value is None or value == "" for value in row):
            continue
        submitted = _calendar_date(row[0])
        if submitted is None:
            raise SatisfactionImportError(f"Fila {line}, columna A: revise la fecha del envío.")
        service = _calendar_date(row[2])
        month = ""
        if service is not None and _FIRST_SERVICE_DATE <= service <= submitted:
            month = service.isoformat()[:7]
        else:
            pending += 1
        key = (month, _site(row[1]), _area_mask(row[4], line), _age(row[9], line))
        topic = _topic_key(row[3])
        if topic:
            topic_counts[(*key, topic)] += 1
        counts = cells[key]
        counts[9] += 1
        for question, answer in enumerate(row[5:8]):
            if answer is None or (isinstance(answer, str) and not answer.strip()):
                continue
            rating = _RATING_INDEX.get(_key(answer))
            if rating is None:
                column = "FGH"[question]
                raise SatisfactionImportError(f"Fila {line}, columna {column}: respuesta de satisfacción desconocida.")
            counts[3 * question + rating] += 1
        if latest_submission is None or submitted > latest_submission:
            latest_submission = submitted
        total += 1
    if total == 0:
        raise SatisfactionImportError("La hoja de satisfacción está vacía.")
    return {
        "sites": list(_SITES), "areas": list(_AREAS), "ages": list(_AGES),
        "cells": [_pack_cell(key, cells[key]) for key in sorted(cells)],
        "total": total, "pending": pending, "latest_submission": latest_submission.isoformat(),
        "imported_at": imported_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        **_topic_summary(topic_counts),
    }


def build_snapshot(stream: BinaryIO, *, imported_at: datetime | None = None) -> dict:
    """Build a full replacement from the form export without retaining individual records."""
    imported_at = imported_at or datetime.now(timezone.utc)
    try:
        _validate_container(stream)
        book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            if "Form Responses 1" in book.sheetnames:
                sheet = book["Form Responses 1"]
            elif len(book.worksheets) == 1:
                sheet = book.worksheets[0]
            else:
                raise SatisfactionImportError("No se encontró la hoja de respuestas «Form Responses 1».")
            sheet.reset_dimensions()
            return _aggregate(sheet.iter_rows(max_col=10, values_only=True), imported_at)
        finally:
            book.close()
    except SatisfactionImportError:
        raise
    except (BadZipFile, InvalidFileException, KeyError, ValueError, TypeError, IndexError,
            OSError, SyntaxError, AttributeError, OverflowError, EOFError, RuntimeError,
            struct.error, zlib.error) as exc:
        raise SatisfactionImportError("El archivo no es un Excel .xlsx legible de la encuesta.") from exc
