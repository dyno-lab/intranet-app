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
    "golden": "Texto libre destacado",
    "last": "Último día de actividades",
}


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)
    revision: int = Field(ge=0)
    day: int | None = Field(default=None, ge=1, le=31)
    index: int | None = Field(default=None, ge=0)
    kind: Literal["activity", "notice", "closed", "golden", "last"] = "activity"
    name: str = Field(default="", max_length=255)
    activity_code_id: int | None = Field(default=None, gt=0)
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


def primary_service(code):
    return code[:2].upper() if code[:2].upper() in SERVICES else "Otros"


def service_codes(items):
    return {key.upper() for item in items for key in _SERVICE.findall(item["code"])}


def plan_code(raw):
    """Keep the calendar's service notation, e.g. 2.f.3 becomes 2B 3.f."""
    code = raw.strip()
    match = re.fullmatch(r"([1-4])\.([a-z])\.(\d+)", code.casefold())
    if not match:
        return code
    service = SERVICES[int(match[1]) - 1]
    suffix = "" if match[2] == service[1].lower() else "." + match[2]
    return f"{service} {match[3]}{suffix}"


def _single_activity(activity):
    return bool(activity and activity.is_active and activity.code.strip()
                and not re.search(r"[/,+]", activity.code))


def catalog_groups(activities):
    groups = {s: [] for s in (*SERVICES, "Otros")}
    for activity in activities:
        if not _single_activity(activity):
            continue
        code = plan_code(activity.code)
        name = " ".join((activity.description or "").split())
        groups[primary_service(code)].append({
            "id": activity.activity_code_id, "raw": activity.code.strip(), "code": code, "name": name,
        })
    for entries in groups.values():
        entries.sort(key=lambda a: [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", a["code"].casefold())])
    return groups


def individual_entries(plan):
    """Expand legacy calendar shorthand on a working copy, never on a published snapshot."""
    def split(item):
        if item.get("activity_code_id") or not re.search(r"[/,+]", item["code"]):
            return [item]
        service = None
        result = []
        for part in re.split(r"[/,+]", item["code"]):
            match = re.fullmatch(r"(?:(1A|2B|3C|4D)\s+)?(\d+\.?[a-z]?)", part.strip(), re.I)
            if not match or not (match[1] or service):
                return [item]
            service = (match[1] or service).upper()
            result.append({**item, "code": f"{service} {match[2]}"})
        return result

    return {**plan, **{key: [part for item in plan[key] for part in split(item)]
                       for key in ("events", "topics")}}


def _same(row, other):
    if row.get("activity_code_id") and other.get("activity_code_id") and row["activity_code_id"] != other["activity_code_id"]:
        return False
    return all(row[k].casefold() == v.casefold() if isinstance(v, str) else row[k] == v
               for k, v in other.items() if k != "activity_code_id")


def change_plan(source, action: str, change: Change, *, activity=None):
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
    item = {"name": name, "code": ""}
    if is_topic or change.kind == "activity":
        if not _single_activity(activity) or activity.activity_code_id != change.activity_code_id:
            raise ValueError("Selecciona una actividad activa del catálogo de Faro.")
        item.update(code=plan_code(activity.code), activity_code_id=activity.activity_code_id)
    elif change.activity_code_id is not None:
        raise ValueError("El texto libre y los avisos no llevan código de actividad.")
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
