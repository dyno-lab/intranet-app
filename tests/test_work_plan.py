import unittest
from types import SimpleNamespace

from app.services.work_plan import Change, change_plan, empty_plan, individual_entries, service_codes, weekly_dates


class PlanCalendarTests(unittest.TestCase):
    def setUp(self):
        self.plan = empty_plan()

    def apply(self, action="event", code=None, **fields):
        activity = None
        if code:
            fields["activity_code_id"] = 1
            activity = SimpleNamespace(activity_code_id=1, code=code, is_active=True)
        change = Change(year=2026, month=12, revision=0, **fields)
        self.plan = change_plan(self.plan, action, change, activity=activity)

    def test_repeat_avoids_closures_duplicates_and_end_of_activities(self):
        self.apply(day=10, kind="closed", name="Concedido")
        self.apply(day=17, kind="last", name="Último día de actividades")
        self.apply(day=17, kind="golden", name="Día de los Dorados")
        self.assertEqual(weekly_dates(self.plan, 3, 31), [17])
        self.apply(day=17, code="1.a.5", name="STREAM")
        self.apply(day=3, code="1.A.5", name="STREAM", repeat=True)
        self.assertEqual([e["day"] for e in self.plan["events"] if e["code"] == "1A 5"], [3, 17])
        with self.assertRaises(ValueError):
            self.apply(day=3, code="1.a.5", name=" stream ")

    def test_general_notices_mixed_services_and_independent_topics(self):
        self.apply(day=5, kind="notice", name="Reunión de equipo")
        self.apply(day=5, code="3.a.31", name="Juegos")
        self.apply("topic", code="3.a.31", name="Primer tema")
        self.apply("topic", code="3.a.31", name="Segundo tema")
        self.apply("topic", index=1, code="3.a.31", name="Tema corregido")
        self.apply("remove-topic", index=0)
        self.assertEqual(self.plan["topics"], [{"code": "3C 31.a", "name": "Tema corregido", "activity_code_id": 1}])
        self.apply(day=6, index=1, code="4.a.11", name="Juegos al aire libre")
        self.apply("remove-event", index=0)
        self.assertEqual(self.plan["events"][0]["day"], 6)
        with self.assertRaises(ValueError):
            self.apply("remove-event", index=1)

    def test_payroll_and_closure_can_coexist_but_days_must_exist(self):
        self.apply("settings", pay=[18, 4], check=[14, 28], value="Todos")
        self.apply(day=18, kind="closed", name="Vacaciones")
        self.assertEqual(self.plan["pay"], [4, 18])
        self.assertEqual(self.plan["check"], [14, 28])
        for action, values in (("settings", {"pay": [31]}), ("event", {"day": 31, "name": "X", "kind": "notice"})):
            with self.assertRaises(ValueError):
                change_plan(self.plan, action, Change(year=2026, month=11, revision=0, **values))
        leap = Change(year=2028, month=2, revision=0, pay=[29])
        self.assertEqual(change_plan(empty_plan(), "settings", leap)["pay"], [29])

    def test_service_markers_ignore_activity_suffixes(self):
        self.plan["events"] = [{"day": 1, "code": "1A 3c / 4D 31a", "name": "Jornada", "kind": "activity"}]
        split = individual_entries(self.plan)
        self.assertEqual([e["code"] for e in split["events"]], ["1A 3c", "4D 31a"])
        self.assertEqual(service_codes(split["events"]), {"1A", "4D"})
        self.assertEqual(individual_entries(split), split)
        self.assertEqual(self.plan["events"][0]["code"], "1A 3c / 4D 31a")

    def test_invalid_fields_do_not_mutate_published_plan(self):
        for code, name in [("", "Actividad"), ("1.a.3", " ")]:
            with self.assertRaises(ValueError):
                self.apply(day=1, code=code, name=name)
        original = self.plan
        self.apply(day=1, code="2.f.3", name="Empleo")
        self.assertEqual(original, empty_plan())
        with self.assertRaises(ValueError):
            self.apply("topic", code="2.b.5", name=" ")
