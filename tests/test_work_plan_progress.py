import unittest
from datetime import date
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app.api.deps import get_db
from app.api.routes import work_plan
from app.core.residential_scope import require_faro_access
from app.models.activity_code import ActivityCode
from app.models.attendance import Attendance
from app.models.work_plan import WorkPlan
from app.services.work_plan_progress import activity_options, monthly_progress
from app.services.work_plan import empty_plan
from app.services.work_plan_store import read_plan, write_plan
from tests import test_participant_transfers as fixtures


def entry(day, code, name="Taller"):
    return {"day": day, "code": code, "name": name, "kind": "activity"}


class CalendarCodeTests(unittest.TestCase):
    def test_alternatives_are_exact_and_keep_separate_programs(self):
        self.assertEqual(activity_options("1A 4/11"), [{"1.a.4"}, {"1.a.11"}])
        self.assertEqual(activity_options("3C 31 / 4D 11.a"),
                         [{"3.c.31", "3.a.31", "3.b.31"}, {"4.a.11", "4.d.11.a"}])
        self.assertEqual(activity_options("2B 3.f"), [{"2.b.3.f", "2.f.3"}])
        self.assertEqual(activity_options("1A 7/14"), [{"1.a.7"}, {"1.a.14"}])
        self.assertFalse(activity_options("3C"))
        self.assertFalse(activity_options("3C 4 / ???"))


class MonthlyProgressTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ParticipantTransferTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.f, self.db = fixture, fixture.db
        self.plan = empty_plan()
        self.plan["events"] = [entry(10, "2B 5")]

    def report(self, today=date(2026, 10, 1)):
        return monthly_progress(self.db, self.f.actor, 2026, 9, self.plan, today=today)

    def test_every_residential_including_zero_and_active_context_only(self):
        report = self.report()
        self.assertEqual((report["complete"], report["done"], report["total"]), (1, 1, 2))
        rows = {row["name"]: row for row in report["rows"]}
        self.assertEqual(rows["Origen"]["percent"], 100)
        self.assertEqual(rows["Destino"]["percent"], 0)
        self.f.actor._active_residential_id = self.f.b.residential_id
        self.assertEqual([row["name"] for row in self.report()["rows"]], ["Destino"])

    def test_no_marks_absent_and_another_period_do_not_count(self):
        self.f.session.session_date = date(2026, 8, 31)
        self.assertEqual(self.report()["done"], 0)
        self.f.session.session_date = date(2026, 9, 11)
        self.assertEqual(self.report(date(2026, 9, 10))["done"], 0)
        self.f.attendance.attended = False
        self.db.commit()
        self.assertEqual(self.report()["done"], 0)
        self.db.delete(self.f.attendance)
        self.db.commit()
        self.assertEqual(self.report()["done"], 0)

    def test_no_synthetic_fulfilment_for_unmeasurable_days(self):
        self.plan["events"] += [{"day": 1, "code": "", "name": "Feriado", "kind": "closed"},
                                entry(2, "3C 99")]
        self.assertEqual(self.report(date(2026, 9, 5))["total"], 0)
        report = self.report()
        self.assertEqual(report["total"], 2)
        self.assertEqual(len(report["unknown"]), 1)
        self.assertEqual(report["complete"], 0)

    def test_multiple_participants_one_session_and_exact_date_precedence(self):
        self.plan["events"] = [entry(4, "2B 5"), entry(10, "2B 5")]
        self.db.add(Attendance(participant_id=self.f.other.participant_id,
                               session_id=self.f.session.session_id, attended=True))
        self.f.session.created_by_user_id = self.f.actor.user_id
        report = self.report()
        self.assertEqual((report["done"], report["total"], report["other_date"]), (1, 4, 0))
        origin = next(r for r in report["rows"] if r["name"] == "Origen")
        first, second = origin["details"]
        self.assertIsNone(first["session"])
        self.assertEqual(second["session"].employee, "Empleado")
        self.assertEqual(second["session"].registered_by, "admin")
        self.assertEqual(second["actual_code"], "2.b.5")
        self.f.session.session_date = date(2026, 9, 9)
        result = self.report()
        self.assertEqual((result["done"], result["other_date"]), (1, 1))
        origin = next(r for r in result["rows"] if r["name"] == "Origen")
        self.assertIsNone(origin["details"][0]["session"])
        self.assertTrue(origin["details"][1]["moved"])

    def test_future_entries_excluded_and_percentage_rounded(self):
        self.plan["events"] = [entry(day, "2B 5") for day in (9, 10, 11, 12)]
        second = self.f.make_session(self.f.a.residential_id, date(2026, 9, 11))
        self.db.add(Attendance(participant_id=self.f.participant.participant_id,
                               session_id=second.session_id, attended=True))
        result = self.report(date(2026, 9, 11))
        self.assertEqual(result["upcoming"], 1)
        self.assertFalse(result["closed"])
        self.assertEqual(result["total"], 6)
        self.assertEqual(next(r for r in result["rows"] if r["name"] == "Origen")["percent"], 66.7)

    def test_overlapping_alternatives_can_be_reassigned_but_not_reused(self):
        self.f.code.code = "1.A.4"
        other = ActivityCode(code="1.a.11", is_active=False)
        self.db.add(other)
        self.db.flush()
        self.plan["events"] = [entry(10, "1A 4/11"), entry(12, "1A 4")]
        self.assertEqual(self.report()["done"], 1)
        second = self.f.make_session(self.f.a.residential_id, date(2026, 9, 9))
        second.activity_code_id = other.activity_code_id
        self.db.add(Attendance(proposal_participant_id=self.f.old.proposal_participant_id,
                               session_id=second.session_id, attended=True))
        result = self.report()
        self.assertEqual((result["done"], result["other_date"], result["complete"]), (2, 2, 1))
        self.f.move()
        self.db.commit()
        self.assertEqual({r["name"]: r["done"] for r in self.report()["rows"]}, {"Origen": 2, "Destino": 0})

    def test_exact_catalog_selection_is_not_an_alias_or_a_free_text_event(self):
        self.f.code.code = "3.a.31"
        other = ActivityCode(code="3.c.31")
        self.db.add(other)
        self.db.flush()
        self.plan["events"] = [
            {"day": 9, "code": "", "name": "Día de lectura", "kind": "golden"},
            {**entry(10, "3C 31"), "activity_code_id": other.activity_code_id},
        ]
        result = self.report()
        self.assertEqual((result["done"], result["total"]), (0, 2))
        self.plan["events"][1].pop("activity_code_id")
        self.assertEqual(self.report()["done"], 1)

    def test_split_december_tutoring_requires_both_codes_not_two_sessions_of_one(self):
        from app.services.work_plan import individual_entries
        self.f.code.code = "1.a.4"
        other = ActivityCode(code="1.a.11")
        self.db.add(other)
        self.db.flush()
        self.plan["events"] = [entry(10, "1A 4/11")]
        self.plan = individual_entries(self.plan)
        second = self.f.make_session(self.f.a.residential_id, date(2026, 9, 12))
        self.db.add(Attendance(participant_id=self.f.participant.participant_id,
                               session_id=second.session_id, attended=True))
        self.assertEqual(self.report()["done"], 1)
        second.activity_code_id = other.activity_code_id
        self.assertEqual(self.report()["done"], 2)

    def test_december_example_uses_catalog_and_only_relevant_visits(self):
        from app.services.full_monthly_report_checklist_goals import AS_NEEDED, FIXED_TARGETS
        plan = work_plan._example(self.f.actor, 2026, 12)
        self.db.add_all(ActivityCode(code=c) for c in (AS_NEEDED | set(FIXED_TARGETS)) - {"2.b.5"})
        result = monthly_progress(self.db, self.f.actor, 2026, 12, plan, today=date(2027, 1, 1))
        self.assertFalse(result["unknown"])
        self.assertTrue(result["targeted"])
        self.assertEqual(result["total"], 128)
        for row in result["rows"]:
            self.assertEqual(row["total"], 64)
            visits = [d["event"]["day"] for d in row["details"] if d["event"]["code"] == "2B 2"]
            self.assertEqual(visits, [3] if row["municipality"] == "Ponce" else [2])

    def test_visits_with_edited_titles_and_general_visits(self):
        self.f.code.code = "2.b.2"
        self.plan["events"] = [entry(3, "2B 2", "Visita al participante - PONCE y Juana Díaz (9 am)"),
                               entry(4, "2B 2", "Visita al participante · Mayaguez"),
                               entry(10, "2B 2", "Visita al participante")]
        result = self.report()
        self.assertEqual({r["name"]: r["total"] for r in result["rows"]}, {"Origen": 2, "Destino": 1})
        self.assertEqual(result["done"], 1)

    def test_page_is_private_and_distinguishes_published_draft_and_example(self):
        WorkPlan.__table__.create(self.f.engine)
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="work-plan-test")
        app.include_router(work_plan.router)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[require_faro_access] = lambda: self.f.actor
        path = "/ui/plan-trabajo"
        period = "?year=2026&month=9"
        followup = path + "/cumplimiento" + period
        actor_id = self.f.actor.user_id
        with TestClient(app) as client, patch.object(work_plan, "datetime") as clock:
            clock.now.return_value.date.return_value = date(2027, 1, 1)
            self.assertEqual(client.get(followup).status_code, 404)
            write_plan(self.db, 2026, 9, 0, "save", actor_id, self.plan)
            write_plan(self.db, 2026, 9, 1, "publish", actor_id)
            draft = {**self.plan, "events": [entry(8, "2B 5", "Actividad no publicada")]}
            write_plan(self.db, 2026, 9, 2, "save", actor_id, draft)
            self.db.commit()
            for role in ("admin", "supervisor"):
                self.f.actor.role = role
                self.assertIn("Ver cumplimiento", client.get(path + period).text)
                self.assertIn("Simular cumplimiento", client.get(path + period + "&edit=true").text)
                response = client.get(followup)
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response.headers["cache-control"])
                self.assertIn("Plan publicado", response.text)
                self.assertIn(f"/ui/listado/{self.f.session.session_id}", response.text)
                self.assertNotIn("Actividad no publicada", response.text)
                self.assertNotIn(self.f.participant.expediente_num, response.text)
                self.assertIn("Actividad no publicada", client.get(followup + "&draft=true").text)
                example = client.get(path + "/cumplimiento?year=2026&month=12&example=true")
                self.assertIn("Simulación", example.text)
                self.assertEqual(read_plan(self.db, 2026, 12).revision, 0)
            self.f.actor._active_residential_id = self.f.b.residential_id
            limited = client.get(followup + "&residential_id=1")
            self.assertIn("Destino", limited.text)
            self.assertNotIn("Origen", limited.text)
            self.assertNotIn(f"/ui/listado/{self.f.session.session_id}", limited.text)
            for role in ("user", "viewer"):
                self.f.actor.role = role
                self.assertNotIn("/cumplimiento", client.get(path + period).text)
                for suffix in ("", "&draft=true", "&example=true"):
                    self.assertEqual(client.get(followup + suffix).status_code, 403)
            self.assertEqual(read_plan(self.db, 2026, 9).revision, 3)
