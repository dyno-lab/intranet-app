import unittest

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from tests import test_full_monthly_report_data as fixtures
from app.api.routes.admin import admin_copy_proposal
from app.models.proposal import Proposal
from app.services.consolidated_proposals import proposal_groups, validate_proposals


class ConsolidatedProposalTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.FullMonthlyReportDataTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db = self.fixture.db
        self.db.connection().connection.driver_connection.create_function(
            "sysutcdatetime", 0, lambda: "2026-07-01 00:00:00"
        )
        self.proposals = self.db.scalars(select(Proposal).order_by(Proposal.proposal_id)).all()
        self.first, self.second, self.third = self.proposals

    def create_links(self):
        self.db.execute(text("CREATE TABLE proposal_copies (proposal_id INTEGER PRIMARY KEY, "
                             "source_proposal_id INTEGER NOT NULL CHECK (source_proposal_id <> proposal_id))"))
        self.db.commit()

    def approve_extension(self):
        self.first.code, self.first.name = "005", "2025-000094-B"
        self.second.code, self.second.name = "006", "2025-000094-C"
        self.db.commit()

    def assert_rejected(self, proposals, detail):
        with self.assertRaises(HTTPException) as error:
            validate_proposals(self.db, proposals)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn(detail, error.exception.detail)

    def test_matching_configuration_alone_never_establishes_origin(self):
        self.assertEqual(proposal_groups(self.db, self.proposals), {1: 1, 2: 2, 3: 3})
        self.assert_rejected([], "propuesta")
        self.assert_rejected(self.proposals[:2], "copia")
        validate_proposals(self.db, [self.first, self.first])
        self.first.code, self.second.code = "005", "006"
        self.db.commit()
        self.assert_rejected(self.proposals[:2], "copia")

    def test_explicit_extension_without_lineage_table_and_no_automatic_expansion(self):
        self.approve_extension()
        self.assertEqual(proposal_groups(self.db, [self.second]), {2: 1})
        validate_proposals(self.db, [self.second, self.first])
        self.assert_rejected(self.proposals, "copia")

    def test_copy_route_records_each_origin_even_when_ancestor_is_not_selected(self):
        self.create_links()
        self.approve_extension()
        source = self.second
        for code in ("007", "008"):
            response = admin_copy_proposal(source.proposal_id, code, "Nueva", None,
                                           self.db, self.fixture.user)
            self.assertEqual(response.status_code, 303)
            source = self.db.scalar(select(Proposal).where(Proposal.code == code))
        self.assertEqual(self.db.execute(text("SELECT proposal_id, source_proposal_id "
                                              "FROM proposal_copies ORDER BY proposal_id")).all(),
                         [(4, 2), (5, 4)])
        self.assertEqual(proposal_groups(self.db, [source, self.first]), {1: 1, 5: 1})
        validate_proposals(self.db, [source, self.first])
        self.assert_rejected([source, self.third], "copia")

    def test_failure_to_save_origin_rolls_back_the_entire_copy(self):
        self.create_links()
        self.db.execute(text("CREATE TRIGGER block_copy BEFORE INSERT ON proposal_copies "
                             "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"))
        self.db.commit()
        with self.assertRaises(IntegrityError):
            admin_copy_proposal(1, "007", "Copia", None, self.db, self.fixture.user)
        self.db.rollback()
        self.assertIsNone(self.db.scalar(select(Proposal).where(Proposal.code == "007")))
        self.assertIsNone(self.db.scalar(text(
            "SELECT proposal_id FROM proposal_activity_codes WHERE proposal_id > 3")))

    def test_explicit_origin_precedes_the_historical_exception(self):
        self.create_links()
        self.approve_extension()
        self.db.execute(text("INSERT INTO proposal_copies VALUES (2, 3)"))
        self.assertEqual(proposal_groups(self.db, self.proposals), {1: 1, 2: 3, 3: 3})
        self.assert_rejected(self.proposals[:2], "copia")

    def test_missing_origin_or_cycle_cannot_join_unrelated_proposals(self):
        self.create_links()
        self.db.execute(text("INSERT INTO proposal_copies VALUES (1, 2), (2, 1), (3, 99)"))
        self.assert_rejected(self.proposals[:2], "copia")
        self.assert_rejected([self.first, self.third], "copia")

    def test_extra_activity_and_presentation_order_do_not_conflict(self):
        self.approve_extension()
        self.fixture.insert("activity_codes", activity_code_id=11, proposal_id=1, code="extra", is_active=True)
        self.fixture.insert("proposal_report_program_population_activity_codes",
                            program_population_id=1, activity_code_id=11)
        self.db.execute(text("UPDATE proposal_report_programs SET sort_order=99 WHERE proposal_id=2"))
        validate_proposals(self.db, self.proposals[:2])

    def test_shared_activity_requires_compatible_configuration(self):
        self.approve_extension()
        cases = (
            ("UPDATE proposal_population_groups SET age_min=18 WHERE proposal_id=2", "poblaci"),
            ("UPDATE proposal_report_programs SET code='P2' WHERE proposal_id=2", "programa"),
            ("UPDATE visit_activity_mappings SET is_active=0 WHERE proposal_id=2", "visitas"),
            ("DELETE FROM proposal_report_program_population_activity_codes "
             "WHERE program_population_id=2", "programa"),
        )
        for sql, detail in cases:
            with self.subTest(sql=sql):
                self.db.execute(text(sql))
                self.assert_rejected(self.proposals[:2], detail)
                self.db.rollback()

    def test_adm_and_vca_use_business_names_and_shared_activity_ids(self):
        self.approve_extension()
        for table, key, mappings, label in (
            ("adm_service_types", "adm_service_type_id", "adm_service_type_activity_codes", "ADM"),
            ("vca_columns", "vca_column_id", "vca_column_activity_codes", "VCA"),
        ):
            with self.subTest(table=table):
                for identifier in (1, 2):
                    self.fixture.insert(table, **{key: identifier}, proposal_id=identifier,
                                        name="Servicio", is_active=True)
                    self.fixture.insert(mappings, **{key: identifier}, activity_code_id=10)
                validate_proposals(self.db, self.proposals[:2])
                record = self.fixture.tables[table]
                self.db.execute(record.update().where(record.c.proposal_id == 2).values(name="Otro"))
                self.assert_rejected(self.proposals[:2], label)
                self.db.rollback()

    def test_validation_does_not_flush_or_commit_pending_edits(self):
        self.approve_extension()
        self.third.description = "Sin guardar"
        validate_proposals(self.db, self.proposals[:2])
        self.assertIn(self.third, self.db.dirty)
        self.assertIsNone(self.db.connection().execute(text(
            "SELECT description FROM proposals WHERE proposal_id=3")).scalar())
