"""Edits to one shared monthly plan. Never change the published snapshot in place."""
import re
from calendar import monthrange
from copy import deepcopy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.roles import ADMIN_ROLE, SUPERVISOR_ROLE

PLAN_EDITOR_ROLES = frozenset({ADMIN_ROLE, SUPERVISOR_ROLE})
SERVICES = ("1A", "2B", "3C", "4D")
WEEKDAYS = ("Domingo", "Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado")
KINDS = {
    "activity": "Actividad con código",
    "notice": "Aviso o actividad sin código",
    "closed": "Feriado, concedido o vacaciones",
    "golden": "Día de los Dorados",
    "last": "Último día de actividades",
}
# Planning labels group several operational codes, even across services.
# They are suggestions, not a link to a specific proposal or attendance record.
PRESETS = {
    "1A 2/9": "Visitas de promoción y seguimiento",
    "1A 4/11": "Tutorías y estudios supervisados",
    "1A 5/12": "STREAM",
    "1A 6/13": "Seguimiento mensual a padres, madres y encargados",
    "1A 7/14": "Arte, cultura, recreación y deportes",
    "2B 2": "Visita al participante",
    "2B 3.f": "Intercesoría para empleo",
    "2B 6": "Talleres de microempresarismo y desarrollo",
    "3C 4": "Talleres de prevención de embarazo y ETS",
    "3C 5/13": "Salud, bienestar, prevención y expresión",
    "3C 20": "Visitas a adultos",
    "3C 20 / 4D 2": "Visitas a adultos y adultos mayores",
    "3C 23": "Reuniones de padres de tutorías Faro Learning",
    "3C 24": "Reuniones de juntas de residentes",
    "3C 25": "Actividades de expresión socioemocional",
    "3C 26": "Salud, bienestar y prevención",
    "3C 31 / 4D 11": "Arte, cultura, recreación y deportes",
    "4D 2": "Visitas a adultos mayores",
    "4D 6": "Actividades de expresión socioemocional",
    "4D 11": "Arte, cultura, recreación y deportes",
}


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)
    revision: int = Field(ge=0)
    day: int | None = Field(default=None, ge=1, le=31)
    index: int | None = Field(default=None, ge=0)
    kind: Literal["activity", "notice", "closed", "golden", "last"] = "activity"
    name: str = Field(default="", max_length=125)
    code: str = Field(default="", max_length=40)
    repeat: bool = False
    value: str = Field(default="", max_length=48)
    pay: list[int] = Field(default_factory=list, max_length=31)
    check: list[int] = Field(default_factory=list, max_length=31)


def empty_plan():
    return {"value": "", "pay": [], "check": [], "topics": [], "events": []}


def weekly_dates(plan, day, days):
    closed = {e["day"] for e in plan["events"] if e["kind"] == "closed"}
    end = next((e["day"] for e in plan["events"] if e["kind"] == "last"), days)
    return [d for d in range(day + 7, end + 1, 7) if d not in closed]


_SERVICE = re.compile(r"(?:^|[/,+-])\s*(1A|2B|3C|4D)(?=\s|$|[/,+-])", re.I)


def service_codes(items):
    return {key.upper() for item in items for key in _SERVICE.findall(item["code"])}


def _code(text):
    code = " ".join(text.split())
    if code[:2].upper() not in SERVICES or not _SERVICE.match(code) or not re.fullmatch(r"[a-zA-Z0-9 ./,+-]+", code):
        raise ValueError("Usa un código de 1A, 2B, 3C o 4D. Puedes combinar códigos con /.")
    return _SERVICE.sub(lambda m: m[0].upper(), code)


def _same(row, other):
    return all(row[k].casefold() == v.casefold() if isinstance(v, str) else row[k] == v
               for k, v in other.items())


def change_plan(source, action: str, change: Change):
    plan = deepcopy(source)
    days = monthrange(change.year, change.month)[1]
    if action == "settings":
        if any(not 1 <= d <= days for d in change.pay + change.check):
            raise ValueError("Selecciona fechas de pago y cuadre dentro del mes.")
        if not change.value.isprintable():
            raise ValueError("Revisa el texto del valor del mes.")
        plan.update(value=change.value, pay=sorted(set(change.pay)), check=sorted(set(change.check)))
        return plan

    if action not in {"event", "remove-event", "topic", "remove-topic"}:
        raise ValueError("Acción del plan desconocida.")
    is_topic = action.endswith("topic")
    rows = plan["topics" if is_topic else "events"]
    idx = change.index
    if idx is not None and idx >= len(rows):
        raise ValueError("La entrada ya no existe. Actualiza el calendario.")
    if action.startswith("remove-"):
        if idx is None:
            raise ValueError("Selecciona la entrada que quieres eliminar.")
        rows.pop(idx)
        return plan

    name = " ".join(change.name.split())
    if not name or not name.isprintable():
        raise ValueError("Escribe el texto de la actividad, el tema o el aviso.")
    code = _code(change.code) if is_topic or change.kind == "activity" else ""
    item = {"name": name, "code": code}
    if not is_topic:
        if not change.day or change.day > days:
            raise ValueError("Selecciona un día válido del mes.")
        item.update(day=change.day, kind=change.kind)
        if change.kind == "last" and any(i != idx and r["kind"] == "last" for i, r in enumerate(rows)):
            raise ValueError("Ya hay un último día de actividades. Edita la fecha existente.")
    if any(i != idx and _same(r, item) for i, r in enumerate(rows)):
        raise ValueError("Esa entrada ya está en el plan.")
    if idx is None:
        rows.append(item)
    else:
        rows[idx] = item
    if change.repeat:
        if is_topic or idx is not None or change.kind == "last":
            raise ValueError("Solo se pueden repetir entradas nuevas de la agenda.")
        for day in weekly_dates(plan, change.day, days):
            copy = {**item, "day": day}
            if not any(_same(r, copy) for r in rows):
                rows.append(copy)
    if not is_topic:
        rows.sort(key=lambda row: row["day"])
    if len(plan["events"]) > 500 or len(plan["topics"]) > 100:
        raise ValueError("El plan admite hasta 500 entradas y 100 temas al mes.")
    return plan
