"""Repeated checkbox values and internal return links for the Faro review screens."""
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import HTTPException

PROGRESS = "/ui/reports/progreso-estudiantil"
VALIDATION = "/automatizaciones/faro/validacion"


def ids(value):
    if value is None:
        return ()
    return value if isinstance(value, tuple) else (value,)


def selected(values, name):
    """Keep single-ID links compatible, without discarding earlier checkbox values."""
    try:
        choices = tuple(dict.fromkeys(int(str(v).strip()) for v in values.getlist(name) if str(v).strip()))
    except ValueError as exc:
        raise HTTPException(422, "Selección inválida.") from exc
    if len(choices) > 500 or any(i < 1 or i > 2147483647 for i in choices):
        raise HTTPException(422, "Selección fuera de rango.")
    if not choices and name in values.getlist("required_group"):
        raise HTTPException(422, "Selecciona al menos una opción en cada grupo.")
    return choices[0] if len(choices) == 1 else choices or None


def return_link(raw, path):
    """Only rebuild known local GET routes. Never navigate directly to user-supplied URLs."""
    if not raw or not raw.startswith(path + "?"):
        return None
    allowed = ({"view", "year", "proposal_id", "residential_id", "subject", "compare", "focus", "participant_id"}
               if path == PROGRESS else
               {"view", "year", "proposal_id", "residential_id", "months", "status", "page", "kind", "finding"})
    params = [(k, v) for k, v in parse_qsl(urlsplit(raw).query) if k in allowed]
    return path + "?" + urlencode(params) if params else None
