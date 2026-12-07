"""SPEC §12.2 A/Bの取得・列対応・型検証を固定期待値と照合する。"""

from codecs import BOM_UTF8
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from csv_automation.confirmation import prepare_confirmation
from csv_automation.contracts import Diagnostics, Encoding, SourceRef
from csv_automation.reading import SnapshotAcquirer
from csv_automation.state import Controller, InputRequest, State
from csv_automation.validation_pipeline import StreamingValidationPipeline
from tools.p2_fixtures import ab_conditions, generate_ab


class SpecAcceptanceTests(unittest.TestCase):
    def test_spec_12_2_a_and_b(self):
        expected = (
            (date(2024, 1, 1), "0001", "001", "架空ペン", Decimal("2"), Decimal("100"), Decimal("200"), "東"),
            (date(2024, 1, 2), "0002", "001", "架空ペン", Decimal("1"), Decimal("100"), Decimal("100"), "東"),
            (date(2024, 2, 29), "0003", "002", "架空帳面", Decimal("0"), Decimal("250"), Decimal("0"), "西"),
            (date(2024, 1, 3), "0004", "001", "架空ペン", Decimal("-1"), Decimal("100"), Decimal("-100"), "東"),
            (date(2025, 1, 1), "0005", "002", "架空帳面", Decimal("3"), Decimal("250"), Decimal("750"), "西"),
            (date(2024, 1, 4), "0006", "003", "架空定規", Decimal("1"), Decimal("50"), None, "東"),
        )

        class AcceptanceConsumer:
            def __init__(self):
                self.rows = []

            def consume(self, row):
                self.rows.append(row)

            def finish(self):
                return tuple(self.rows)

            def discard(self):
                self.rows.clear()

        with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as worker:
            a, b = generate_ab(Path(tmp).resolve())
            a_bytes = a.path.read_bytes()
            self.assertTrue(a_bytes.startswith(BOM_UTF8))
            self.assertEqual(a_bytes.count(b"\r\n"), 4)
            self.assertEqual(a_bytes.count(b"\n"), 4)
            b_bytes = b.path.read_bytes()
            self.assertEqual(b_bytes.count(b"\n"), 4)
            self.assertNotIn(b"\r", b_bytes)
            requests = (InputRequest("A", a.path), InputRequest("B", b.path))
            controller = Controller()
            operation = controller.begin_acquisition(requests)
            result = worker.submit(SnapshotAcquirer().acquire, requests, operation.cancel).result()
            self.assertEqual(result.diagnostics, Diagnostics())
            self.assertTrue(controller.finish_acquisition(operation, result.snapshots, result.diagnostics))

            controller.set_conditions(ab_conditions())
            confirmation = controller.begin_confirmation()
            preview = worker.submit(prepare_confirmation, confirmation).result()
            self.assertEqual([file.encoding for file in preview.files], [Encoding.UTF8_BOM, Encoding.CP932])
            self.assertEqual(preview.files[1].mapping.headers,
                             ("店舗", "受注日", "注文ID", "品番", "品名", "個数", "単価円", "金額円"))
            self.assertTrue(controller.finish_confirmation(confirmation, preview))
            self.assertTrue(controller.confirm_mapping(preview))
            request = controller.begin_validation()
            outcome = worker.submit(StreamingValidationPipeline().run, request, AcceptanceConsumer()).result()
            self.assertEqual(outcome.diagnostics, Diagnostics())
            self.assertTrue(controller.finish_validation(request, outcome))
            self.assertIs(controller.validation_evidence, outcome.evidence)
            self.assertEqual(controller.view.state, State.UNVALIDATED)
            self.assertFalse(controller.view.can_save)

            rows = outcome.consumed.value
            self.assertEqual(tuple(row.values for row in rows), expected)
            self.assertEqual(tuple(tuple(type(value) for value in row.values) for row in rows),
                             tuple(tuple(type(value) for value in values) for values in expected))
            self.assertEqual(tuple(row.source for row in rows),
                             tuple(SourceRef(source, index, (index + 1, index + 1))
                                   for source in ("A", "B") for index in (1, 2, 3)))
            self.assertEqual([(file.source_id, file.record_count, file.missing_counts,
                               file.unmapped_common_columns) for file in outcome.evidence.files],
                             [("A", 3, (0, 0, 0, 0, 0, 0, 0, 0), ()),
                              ("B", 3, (0, 0, 0, 0, 0, 0, 1, 0), ())])
