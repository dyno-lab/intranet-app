from __future__ import annotations

import logging
import unittest
from unittest.mock import patch

from uvicorn.config import LOGGING_CONFIG
from uvicorn.logging import AccessFormatter

from app.core.access_log import install_access_log_filter


class AccessLogRedactionTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("uvicorn.access")
        self.enterContext(patch.object(self.logger, "filters", []))
        install_access_log_filter()

    def test_removes_query_and_numeric_path_segments_before_formatting(self):
        formatter = AccessFormatter(fmt=LOGGING_CONFIG["formatters"]["access"]["fmt"], use_colors=False)
        cases = (
            ("/auth/google/callback?code=fake-code&state=fake-state", "/auth/google/callback", 303),
            ("/ui/search%3F?q=example&next=/home?flag", "/ui/search%3F", 403),
            ("/ui/new-list/541/history/78?tab=record", "/ui/new-list/{id}/history/{id}", 200),
            ("/community/participants/817/identity", "/community/participants/{id}/identity", 200),
            ("/ui/school-grades/154", "/ui/school-grades/{id}", 404),
            ("/api/v1/reports/2026-Q4", "/api/v1/reports/2026-Q4", 200),
            ("/home", "/home", 200),
        )
        for target, path, status in cases:
            with self.subTest(path=path):
                with self.assertLogs(self.logger) as logs:
                    self.logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1234", "GET", target, "1.1", status)
                record = logs.records[0]
                expected = f'127.0.0.1:1234 - "GET {path} HTTP/1.1" {status}'
                self.assertEqual(record.getMessage(), expected)
                self.assertIn(expected, formatter.format(record))

    def test_leaves_non_http_messages_unchanged(self):
        with self.assertLogs(self.logger) as logs:
            self.logger.info("%s %s %s %s %s", "a", "b", "c?d", "e", "f")
            self.logger.info("Ready?")
        self.assertEqual([entry.getMessage() for entry in logs.records], ["a b c?d e f", "Ready?"])

    def test_repeated_installation_adds_one_filter(self):
        install_access_log_filter()
        self.assertEqual(len(self.logger.filters), 1)
