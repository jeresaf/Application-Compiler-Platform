"""Synthetic accepted-history adapter checks for the cardinality candidate."""
from pathlib import Path
import hashlib
import json
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'tooling'), str(ROOT / 'tooling/tests')]
from engineering.cardinality.successor import CardinalityCandidate, SuccessorCandidate
from test_canonical03_migrations import fixture


class CardinalityEvolutionTests(unittest.TestCase):
    def test_compact_contract_binds_exact_runtime_model(self):
        runtime_path = 'backend/src/main/resources/acp-model.json'
        model_bytes = '{"nodes":[]}\n'
        rows = [{'path': 'contracts/target-ir.json', 'text': model_bytes},
                {'path': runtime_path, 'text': model_bytes}]
        payload = {'model': {'nodes': [{'kind': 'Relation'}]}}
        candidate = CardinalityCandidate()
        with patch.object(SuccessorCandidate, '_call', return_value=rows), patch(
            'engineering.cardinality.successor.apply_cardinality', side_effect=lambda rows, *_: rows,
        ):
            result = candidate._call('plan', payload)
            self.assertEqual(result[1]['text'], model_bytes)
            self.assertEqual(json.loads(result[0]['text']), {
                'schema': 'acp-native-target-reference/1',
                'path': runtime_path,
                'sha256': hashlib.sha256(model_bytes.encode()).hexdigest(),
            })
            with self.assertRaisesRegex(ValueError, 'CARDINALITY_TARGET_IR_MIRROR_DRIFT'):
                candidate._call('plan', payload)

    def test_accepted_nullable_field_admitted(self):
        args = fixture(optional=True, nullable=True)
        result = CardinalityCandidate().plan_upgrade(*args).read()
        self.assertIn('ADD COLUMN', result['sql'])
        self.assertNotIn('UPDATE ', result['sql'])
        self.assertEqual(result['phase3PlanDigest'], args[2].read()['planDigest'])

    def test_guarded_bulk_backfill_rejected(self):
        with self.assertRaisesRegex(ValueError, 'CARDINALITY_UPGRADE_COORDINATED_BACKFILL_REQUIRED'):
            CardinalityCandidate().plan_upgrade(*fixture())

    def test_guarded_single_tenant_backfill_requires_exact_approved_binding(self):
        from compiler_contracts import Document
        from test_target_migrations import FixtureAcceptedHistory

        previous, current, plan, bindings, _ = fixture()
        approved = Document.of({**bindings.read(), 'cardinalityBackfillTenant': 'tenant-one'})
        result = CardinalityCandidate().plan_upgrade(
            previous, current, plan, approved, FixtureAcceptedHistory(plan, approved),
        ).read()
        sql = result['sql']
        self.assertIn('ACCESS EXCLUSIVE MODE NOWAIT', sql)
        self.assertLess(sql.index('ACP_CARDINALITY_BACKFILL_POPULATION'), sql.index('acp_cardinality_enter'))
        self.assertLess(sql.index('acp_cardinality_enter'), sql.index('UPDATE '))

    def test_absent_accepted_history_still_rejected(self):
        class MissingHistory:
            def read_accepted_plan(self, digest):
                raise KeyError(digest)

        args = fixture(optional=True)
        with self.assertRaisesRegex(ValueError, 'UNACCEPTED_HISTORY'):
            CardinalityCandidate().plan_upgrade(*args[:-1], MissingHistory())
