"""Regression for the live 2026-12-08 schema: the optional owner relation was removed."""
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import qa_dashboard as q
import generate_defect_dashboard as g


def schema():
    fields = {'이름': 'title', '선택': 'select', '날짜': 'date', 'TC 개발 유/무': 'select', 'TC 개수': 'number'}
    props = {name: {'type': kind, kind: {}} for name, kind in fields.items()}
    props['선택']['select']['options'] = [{'name': s} for s in q.TASK_STATES]
    # Actual new relations must not be inferred to be the deleted owner relation.
    props.update({'Testcase': {'type': 'relation'}, '테스트 결과서': {'type': 'relation'}})
    return {'properties': props}


def api(current):
    return SimpleNamespace(database_schema=lambda _: current,
        fetch_database_pages=lambda *_: [{'id': 'task', 'properties': {
            '이름': {'type': 'title', 'title': [{'plain_text': 'fixture'}]},
            '선택': {'type': 'select', 'select': {'name': '테스트 홀딩'}},
            'Testcase': {'type': 'relation', 'relation': [{'id': 'not-an-owner'}]},
        }}], plain_text=g.plain_text, notion_request=Mock())


class TaskSchemaTests(unittest.TestCase):
    def test_removed_optional_owner_relation_does_not_block_sync(self):
        source = api(schema())
        with tempfile.TemporaryDirectory() as tmp:
            result = q.sync_source(Path(tmp)/'tasks.json', lambda: q.fetch_tasks(source))
        self.assertEqual(result['status'], 'ok')
        row = result['data']['rows'][0]
        self.assertEqual(row['owners'], [])
        self.assertEqual(row['relations'], [])
        self.assertEqual(row['state'], '보류')
        source.notion_request.assert_not_called()

    def test_present_relation_with_wrong_type_remains_a_schema_error(self):
        current = schema(); current['properties'][q.TASK_RELATION] = {'type': 'rich_text'}
        with self.assertRaises(q.SchemaError) as ctx:
            q.fetch_tasks(api(current))
        self.assertEqual(ctx.exception.field, q.TASK_RELATION)

    def test_core_schema_change_is_still_blocked_and_identified(self):
        current = schema(); current['properties']['날짜']['type'] = 'rich_text'
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(output):
            result = q.sync_source(Path(tmp)/'tasks.json', lambda: q.fetch_tasks(api(current)))
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['errorCode'], 'schema_changed')
        self.assertIn('field=날짜 expected=date actual=rich_text', output.getvalue())

    def test_verified_holding_state_is_not_completed_or_overdue(self):
        row = q.normalize_tasks([{'id':'t', 'properties': {
            '선택': {'type':'select', 'select':{'name':'테스트 홀딩'}},
            '날짜': {'type':'date', 'date':{'start':'2026-11-01','end':'2026-11-02'}},
        }}], g.plain_text, today=date(2026,12,8))[0]
        self.assertEqual(row['state'], '보류')
        self.assertFalse(row['overdue'])

    def test_renamed_date_and_followup_date_are_collected(self):
        current = schema()
        properties = current['properties']
        properties['일정1'] = properties.pop('날짜')
        properties['일정2'] = {'type': 'date'}
        source = api(current)
        page = source.fetch_database_pages()[0]
        source.fetch_database_pages = lambda *_: [page]
        page['properties'].update({
            '선택': {'type': 'select', 'select': {'name': '테스트 진행중'}},
            '일정1': {'date': {'start': '2026-11-03', 'end': '2026-11-05'}},
            '일정2': {'date': {'start': '2099-12-20', 'end': None}},
        })
        row = q.fetch_tasks(source)['rows'][0]
        self.assertEqual(row['schedules'], [
            {'label': '일정1', 'start': '2026-11-03', 'end': '2026-11-05'},
            {'label': '일정2', 'start': '2099-12-20', 'end': ''},
        ])
        self.assertEqual((row['start'], row['end']), ('2099-12-20', ''))
        self.assertFalse(row['overdue'])

        page['properties']['일정2']['date'] = None
        row = q.fetch_tasks(source)['rows'][0]
        self.assertEqual(len(row['schedules']), 1)
        self.assertEqual((row['start'], row['end']), ('2026-11-03', '2026-11-05'))
        self.assertTrue(row['overdue'])

    def test_followup_with_wrong_type_is_rejected(self):
        current = schema()
        current['properties']['일정2'] = {'type': 'rich_text'}
        with self.assertRaises(q.SchemaError) as ctx:
            q.fetch_tasks(api(current))
        self.assertEqual(ctx.exception.field, '일정2')


if __name__ == '__main__': unittest.main()
