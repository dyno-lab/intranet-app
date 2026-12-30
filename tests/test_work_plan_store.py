import unittest
from datetime import timedelta

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models.work_plan import WorkPlan
from app.services.work_plan_store import PlanConflict, read_plan, write_plan


class WorkPlanStoreTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        WorkPlan.__table__.create(engine)
        self.db = Session(engine, autoflush=False)
        self.addCleanup(self.db.close)
        self.plan = {
            "value": "Confianza",
            "topics": [{"code": "1A 5/12", "name": "Arte y expresión"}],
            "events": [{"day": 3, "name": "Día de los Dorados", "kind": "golden", "code": ""}],
            "pay": [6, 20],
            "check": [2, 16, 30],
        }

    def test_draft_does_not_change_published_month_until_publication(self):
        period = (self.db, 2026, 11)
        state = read_plan(*period)
        self.assertEqual((state.revision, state.version), (0, 0))
        self.assertIsNone(state.published_at)
        self.assertIsNone(state.draft)
        self.assertIsNone(state.published)
        self.assertIsNone(self.db.scalar(select(WorkPlan)))

        # A single draft can be opened and published by different supervisors.
        saved = write_plan(*period, 0, "save", 15, self.plan)
        self.assertEqual((saved.revision, saved.version), (1, 0))
        self.assertIsNone(saved.published)
        self.db.commit()
        self.assertEqual(read_plan(*period).draft, self.plan)
        self.assertIsNone(read_plan(self.db, 2027, 11).draft)
        self.assertIsNone(read_plan(self.db, 2026, 12).draft)
        published = write_plan(*period, 1, "publish", 42)
        self.assertEqual((published.revision, published.version), (2, 1))
        self.assertIsNone(published.draft)
        self.assertEqual(published.published, self.plan)
        self.assertEqual(published.published_at.utcoffset(), timedelta(0))

        changes = dict(self.plan, value="Gratitud")
        draft = write_plan(*period, 2, "save", 15, changes)
        self.assertEqual(draft.draft, changes)
        self.assertEqual(draft.published, self.plan)
        self.assertEqual(draft.published_at, published.published_at)
        discarded = write_plan(*period, 3, "discard", 15)
        self.assertIsNone(discarded.draft)
        self.assertEqual(discarded.published, self.plan)
        self.assertEqual(discarded.version, 1)
        row = self.db.execute(select(WorkPlan.__table__)).one()
        self.assertEqual((row.updated_by_user_id, row.published_by_user_id), (15, 42))
        write_plan(*period, 4, "save", 15, changes)
        amendment = write_plan(*period, 5, "publish", 15)
        self.assertEqual((amendment.revision, amendment.version), (6, 2))
        self.assertEqual(amendment.published, changes)
        self.assertIsNone(amendment.draft)

    def test_conflicting_edits_never_replace_or_publish_another_draft(self):
        period = (self.db, 2026, 12)
        for action in ("publish", "discard"):
            with self.assertRaises(PlanConflict):
                write_plan(*period, 0, action, 1)
        write_plan(*period, 0, "save", 1, self.plan)
        self.db.commit()
        # A second editor loaded the empty month before the insert.
        with self.assertRaises(PlanConflict):
            write_plan(*period, 0, "save", 2, {"value": "Otra versión"})
        self.db.rollback()
        write_plan(*period, 1, "save", 1, dict(self.plan, value="Respeto"))
        self.db.commit()
        for action in ("publish", "discard", "save"):
            with self.assertRaises(PlanConflict):
                write_plan(*period, 1, action, 2, self.plan if action == "save" else None)
            self.db.rollback()
        self.assertEqual(read_plan(*period).draft["value"], "Respeto")
        self.assertIsNone(read_plan(*period).published)
        write_plan(*period, 2, "discard", 1)
        self.db.commit()
        # Discarding the only draft must not reset the revision to zero.
        for action in ("publish", "discard"):
            with self.assertRaises(PlanConflict):
                write_plan(*period, 3, action, 1)
            self.db.rollback()
        self.assertEqual(read_plan(*period).revision, 3)

    def test_transaction_owner_can_roll_back_publication(self):
        period = (self.db, 2026, 12)
        write_plan(*period, 0, "save", 1, self.plan)
        self.db.commit()
        write_plan(*period, 1, "publish", 1)
        self.db.rollback()
        state = read_plan(*period)
        self.assertEqual((state.revision, state.version), (1, 0))
        self.assertEqual(state.draft, self.plan)
        self.assertIsNone(state.published)
