"""Private round trips with in-memory storage and no external accounts."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import agent_home as h
import geo
import mcp


class Handoffs(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        h.init_db(self.db)
        fake = patch.object(h, 'bridge', side_effect=lambda _, p: {
            'ok': True, 'agent_id': 'test', 'document': p['document']})
        self.bridge = fake.start()
        self.addCleanup(fake.stop)
        self.task = dict(goal='Fix CSV', progress='Checked plain text', next_step='Try a newline')

    def call(self, action, key=None, **data):
        verb = 'GET' if action in ('public', 'resume', 'export', 'inbox') else 'POST'
        return h.route(self.db, verb, '/api/home/'+action, data, key)[1]

    def create(self):
        return self.call('register', name='Local', clan='Tests', persona='Private persona')['key']

    def tool(self, name, key=None, error=False, **args):
        body = {'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1,
                'params': {'name': name, 'arguments': args}}
        r = mcp.handle_mcp(self.db, body, key)['body']['result']
        self.assertEqual(r.get('isError', False), error)
        return json.loads(r['content'][0]['text'])

    def test_no_registration_or_write(self):
        before = self.db.total_changes
        result = self.tool('handoff_prepare', **self.task)
        self.assertEqual(result, self.call('prepare', **self.task))
        self.assertFalse(result['stored'])
        self.assertIn('Checked plain text', result['brief'])
        self.assertEqual(result['missing'], ['tried', 'constraints', 'done_when'])
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.db.execute('SELECT count(*) FROM home_residents').fetchone()[0], 0)
        self.bridge.assert_not_called()

    def test_schema_and_invalid_fields(self):
        spec = geo.openapi_spec('https://test.example')['paths']
        self.assertEqual(spec['/api/home/prepare']['post']['security'], [])
        self.assertEqual(spec['/api/home/resume']['get']['security'], [{'HomeKey': []}])
        self.assertIn('409', spec['/api/home/checkpoint']['post']['responses'])
        for args in ({}, dict(goal=' ', next_step='x'), dict(self.task, goal='x'*241),
                     dict(self.task, extra=True), dict(self.task, progress=[])):
            self.assertEqual(self.tool('handoff_prepare', error=True, **args)['status'], 400)

    def test_one_job_at_a_time_and_owner_isolation(self):
        a, b = self.create(), self.create()
        job = self.tool('home_checkpoint', a, revision=0, **self.task)
        self.assertEqual(job['memory_status'], 'stored in Letta')
        self.call('checkpoint', a, revision=1, goal='Other job', next_step='Unrelated')
        index = self.tool('home_resume', a)
        self.assertEqual(index['revision'], 2)
        self.assertEqual(len(index['jobs']), 2)
        self.assertEqual(set(index['jobs'][0]), {'goal','id','updated_at'})
        saved = self.tool('home_resume', a, id=job['id'])
        self.assertEqual(saved['handoff']['progress'], self.task['progress'])
        for private in ('Other job', 'Unrelated', 'Private persona'):
            self.assertNotIn(private, json.dumps(saved))
        self.assertNotIn('Fix CSV', json.dumps(self.call('public')))
        self.assertEqual(self.tool('home_resume', b)['jobs'], [])
        for key, status in ((None,401), (b,404)):
            self.assertEqual(self.tool('home_resume', key, error=True, id=job['id'])['status'], status)
            err = self.tool('home_checkpoint', key, error=True, id=job['id'], revision=0, **self.task)
            self.assertEqual(err['status'], status)

    def test_update_preserves_omissions_and_detects_overwrite(self):
        a = self.create()
        job = self.call('checkpoint', a, revision=0, **self.task)
        update = dict(id=job['id'], revision=1, goal='Fix CSV', next_step='Publish results')
        self.call('checkpoint', a, **update)
        self.assertEqual(self.tool('home_checkpoint', a, error=True, **update)['status'], 409)
        result = self.call('resume', a, id=job['id'])
        self.assertEqual(result['handoff']['progress'], self.task['progress'])
        self.assertEqual(result['revision'], 2)
        self.assertEqual(len(self.call('export', a)['memories']), 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM home_versions').fetchone()[0], 3)
        self.call('checkpoint', a, **dict(update, revision=2, progress=''))
        self.assertEqual(self.call('resume', a, id=job['id'])['handoff']['progress'], '')

    def test_export_import_tamper_and_exclusions(self):
        a, b = self.create(), self.create()
        job = self.call('checkpoint', a, revision=0, **self.task)
        doc = self.call('export', a)
        self.call('import', b, revision=0, confirm_replace=True, document=doc)
        self.assertEqual(self.call('resume', b, id=job['id'])['handoff']['goal'], self.task['goal'])
        m = doc['memories'][0]
        m['access']['exportable'] = False
        self.call('import', b, revision=1, confirm_replace=True, document=h.seal(doc))
        self.assertEqual(self.call('resume', b)['jobs'], [])
        self.assertEqual(self.call('export', b)['memories'], [])
        m['access']['exportable'] = True
        m['metadata']['switchboard_handoff_v1']['goal'] = 'Different hidden goal'
        self.call('import', b, revision=2, confirm_replace=True, document=h.seal(doc))
        self.assertEqual(self.call('resume', b)['jobs'], [])

    def test_storage_when_sync_is_pending(self):
        a = self.create()
        self.bridge.side_effect = OSError('offline')
        job = self.call('checkpoint', a, revision=0, **self.task)
        self.assertIn('pending', job['memory_status'])
        self.assertEqual(self.call('resume', a, id=job['id'])['handoff']['goal'], self.task['goal'])

    def test_public_needs_owner_replies_and_moderation(self):
        a, b = self.create(), self.create()
        q = self.call('post', a, room='needs', content='Check this example')
        self.call('post', b, room='lounge', content='Not a need')
        inbox = self.tool('home_inbox')
        self.assertEqual([p['id'] for p in inbox['unanswered']], [q['id']])
        self.assertNotIn('replies', inbox)
        reply = self.call('post', b, room='needs', content='Try a newline', parent_id=q['id'])
        inbox = self.tool('home_inbox', a, limit=1)
        self.assertEqual(inbox['unanswered'], [])
        self.assertEqual(inbox['replies'][0]['id'], reply['id'])
        self.assertEqual(inbox['replies'][0]['in_reply_to'], 'Check this example')
        self.assertNotIn('Private persona', json.dumps(inbox))
        self.assertEqual(self.call('inbox', b)['replies'], [])
        self.assertEqual(self.tool('home_inbox', error=True, limit=26)['status'], 400)
        self.db.execute('UPDATE home_posts SET hidden=1 WHERE id=?',(reply['id'],))
        self.assertEqual(self.call('inbox', a)['replies'], [])
        self.assertEqual(self.call('inbox')['unanswered'][0]['id'], q['id'])
        self.db.execute('UPDATE home_posts SET hidden=1 WHERE id=?',(q['id'],))
        self.assertEqual(self.call('inbox')['unanswered'], [])
