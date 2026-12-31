from datetime import date, timedelta
from types import SimpleNamespace
import unittest

from fastapi import HTTPException
from sqlalchemy import select

from tests import test_participant_courses as fixtures
from app.models.notification import FaroAnnouncement
from app.services.notifications import (
    announce_work_plan, announcement_notifications, mark_announcement_read,
)


class WorkPlanNotificationTests(unittest.TestCase):
    def setUp(self):
        source = fixtures.ParticipantCoursesTests()
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.db = source.db
        self.supervisor = SimpleNamespace(role="supervisor", user_id=1, _active_residential_id=1)
        self.employee = SimpleNamespace(role="user", user_id=2, _active_residential_id=2)

    def test_publication_includes_all_faro_roles_and_residentials_with_one_month_link(self):
        announce_work_plan(self.db, self.supervisor, 2027, 1, 1)
        self.db.commit()
        for user in (self.supervisor, self.employee, SimpleNamespace(role="user", user_id=3, _active_residential_id=1),
                     SimpleNamespace(role="admin", user_id=4), SimpleNamespace(role="viewer", user_id=5)):
            with self.subTest(role=user.role):
                item, = announcement_notifications(self.db, user)
                self.assertIn("enero 2027", item["title"])
                self.assertIn("publicado", item["title"])
                self.assertEqual(item["actions"], [
                    {"label": "Ver plan de trabajo", "url": "/ui/plan-trabajo?year=2027&month=1"},
                ])
        notice = self.db.scalar(select(FaroAnnouncement))
        self.assertEqual(notice.created_by_user_id, 1)
        self.assertEqual(notice.ends_on, notice.starts_on + timedelta(days=30))
        self.assertFalse(announcement_notifications(self.db, self.employee, today=notice.ends_on + timedelta(days=1)))

    def test_amendment_replaces_only_that_period_and_can_roll_back_together(self):
        announce_work_plan(self.db, self.supervisor, 2026, 11, 1)
        announce_work_plan(self.db, self.supervisor, 2026, 12, 1)
        self.db.commit()
        december, november = announcement_notifications(self.db, self.employee)
        mark_announcement_read(self.db, self.employee, december["announcement_id"])
        announce_work_plan(self.db, self.supervisor, 2026, 12, 2)
        self.db.rollback()
        current, previous = announcement_notifications(self.db, self.employee)
        self.assertFalse(current["unread"])
        self.assertEqual(current["id"], december["id"])
        self.assertEqual(previous, november)
        announce_work_plan(self.db, self.supervisor, 2026, 12, 2)
        self.db.commit()
        current, previous = announcement_notifications(self.db, self.employee)
        self.assertEqual(previous, november)
        self.assertNotEqual(current["id"], december["id"])
        self.assertTrue(current["unread"])
        self.assertIn("enmendado", current["title"])
        self.assertEqual(current["actions"], december["actions"])

    def test_only_plan_editors_can_trigger_a_published_notice(self):
        for role in ("user", "viewer"):
            with self.subTest(role=role), self.assertRaises(HTTPException) as caught:
                announce_work_plan(self.db, SimpleNamespace(role=role, user_id=1), 2026, 12, 1)
            self.assertEqual(caught.exception.status_code, 403)
        with self.assertRaises(ValueError):
            announce_work_plan(self.db, self.supervisor, 2026, 12, 0)
        self.assertFalse(announcement_notifications(self.db, self.employee))
        announce_work_plan(self.db, SimpleNamespace(role="admin", user_id=1), 2026, 12, 1)
        self.assertEqual(len(announcement_notifications(self.db, self.employee)), 1)

    def test_links_stay_limited_to_supported_actions(self):
        for url in ("/ui/monthly-attendance?year=2026", "https://example.com/ui/plan-trabajo?year=2026&month=1",
                    "/ui/plan-trabajo?year=2026&month=1&other=1"):
            self.db.add(FaroAnnouncement(title="Aviso", message="Texto", starts_on=date.today(),
                                         created_by_user_id=1, action_url=url))
        self.db.commit()
        extra, external, monthly = announcement_notifications(self.db, self.employee)
        self.assertEqual(extra["actions"], [])
        self.assertEqual(external["actions"], [])
        self.assertEqual(monthly["actions"][0]["label"], "Ver confirmación mensual")
