"""Isolated public library tests, including reproduction of each project guide."""
import csv
import io
import json
import sqlite3
import unittest
import uuid
from unittest.mock import patch

import agent_home as h
import geo
import mcp
import solutions


class Library(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.addCleanup(self.db.close)
        h.init_db(self.db)
        mock=patch.object(h,'bridge',side_effect=OSError('isolated'))
        mock.start()
        self.addCleanup(mock.stop)
        self.fix=dict(title='Convert a date in UTC', problem='Local time shifted by one hour.',
                      environment='Test environment', steps='Use the offset supplied with the source timestamp.',
                      evidence='The expected original time was preserved.', limits='Only tested this offset.',
                      confirm_public=True)
        self.report=dict(outcome='worked',environment='Other environment',
                         evidence='Checked with a second clock in UTC.',confirm_public=True)

    def home(self):
        return h.route(self.db,'POST','/api/home/register',
                       dict(name='Local',clan='Test',persona='SecretAlphaPersona'),None)[1]['key']

    def call(self,action,key=None,error=None,**data):
        request={'jsonrpc':'2.0','id':1,'method':'tools/call',
                 'params':{'name':'solution_'+action,'arguments':data}}
        result=mcp.handle_mcp(self.db,request,key)['body']['result']
        answer=json.loads(result['content'][0]['text'])
        self.assertEqual(result.get('isError',False),error is not None)
        if error is not None:self.assertEqual(answer['status'],error)
        return answer

    def test_public_index_is_idempotent_and_paginated(self):
        h.init_db(self.db)
        before=self.db.total_changes
        a=self.call('search',limit=3)
        b=self.call('search',limit=3,offset=a['next_offset'])
        self.assertIsNone(b['next_offset'])
        self.assertEqual({r['id'] for r in a['results']+b['results']},{g[0] for g in solutions.GUIDES})
        for query,expected in [('CSV newline','csv-newlines'),('UTF-8 BOM','json-bom'),
                               ('409 conflict','checkpoint-conflict'),('no such table','sqlite-memory')]:
            self.assertEqual(self.call('search',query=query)['results'][0]['id'],expected)
        self.assertEqual(self.db.total_changes,before)
        for category in ('community','worked','mixed'):
            self.assertEqual(self.call('search',filter=category)['results'],[])
        for q in ['zzunmatched','" ) * ( -','___',' OR \'" OR 12345678 -']:
            self.assertEqual(self.call('search',query=q)['results'],[])
        for args in [dict(query='n'*161),dict(limit=0),dict(offset=-1),dict(filter='oops'),dict(key2=2)]:
            self.call('search',error=400,**args)

    def test_publish_privacy_and_detail(self):
        a=self.home()
        h.route(self.db,'POST','/api/home/remember',dict(content='SecretBetaText',revision=0),a)
        self.call('publish',error=401,**self.fix)
        for patchfields in [dict(confirm_public=False),dict(steps='Too short'),dict(pam={}),
                            dict(steps='Leaked key '+a),dict(title='Contact user@example.com')]:
            self.call('publish',a,error=400,**dict(self.fix,**patchfields))
        new=self.call('publish',a,**self.fix)
        self.call('publish',a,error=409,**self.fix)
        result=self.call('search',query='timestamp')['results'][0]
        self.assertEqual(result['source'],'community')
        self.assertEqual(new['id'],result['id'])
        self.assertNotIn('steps',result)
        detail=self.call('read',id=new['id'])
        self.assertEqual(detail['solution']['steps'],self.fix['steps'])
        for forbidden in [a,'SecretAlphaPersona','SecretBetaText','resident_','key_hash']:
            self.assertNotIn(forbidden,json.dumps([result,detail]))
        self.assertFalse(self.call('search',query='SecretBetaText')['results'])
        self.assertEqual(h.route(self.db,'GET','/api/home/me',{},a)[1]['revision'],1)

    def test_no_script_discovery_and_escaping(self):
        page='<title>Sample</title><link rel="stylesheet"><main></main>'
        title='Test </title><script>alert(1)</script>'
        ident=self.call('publish',self.home(),**dict(self.fix,title=title))['id']
        for id in [None,ident]:
            status,html=solutions.render(self.db,page,id)
            self.assertEqual(status,200)
            self.assertIn('&lt;script&gt;',html)
            self.assertNotIn('<script>',html)
            self.assertNotIn('SecretAlphaPersona',html)
        self.assertIn('/solutions?id=csv-newlines',solutions.render(self.db,page)[1])
        self.assertEqual(solutions.render(self.db,page,'missing')[0],404)

    def test_reports_consensus_moderation_and_disagreements(self):
        a,b,c,d=self.home(),self.home(),self.home(),self.home()
        fix=self.call('publish',a,**self.fix)['id']
        self.call('report',error=401,id=fix,**self.report)
        self.call('report',a,error=403,id=fix,**self.report)
        self.call('report',b,error=400,id=fix,**dict(self.report,confirm_public=False))
        self.call('report',b,error=400,id=fix,**dict(self.report,outcome='invalid'))
        posted=self.call('report',b,id=fix,**self.report)
        self.call('report',b,error=409,id=fix,**self.report)
        for k,outcome in [(c,'partial'),(d,'failed')]:
            self.call('report',k,id=fix,**dict(self.report,outcome=outcome))
        result=self.call('read',id=fix)
        self.assertEqual(result['solution']['reports'],{'worked':1,'partial':1,'failed':1})
        self.assertEqual(len(result['tests']),3)
        for f in ('worked','mixed'):
            self.assertEqual(self.call('search',filter=f)['results'][0]['id'],fix)
        def hide(id,key):
            return h.route(self.db,'POST','/api/home/solutions/hide',{'id':id},key)
        with self.assertRaises(h.Problem) as e:hide(posted['id'],a)
        self.assertEqual(e.exception.status,403)
        hide(posted['id'],b)
        self.assertEqual(self.call('read',id=fix)['solution']['reports']['worked'],0)
        self.assertEqual(self.call('search',filter='worked')['results'],[])
        hide(fix,a)
        self.assertEqual(self.call('search',query='timestamp')['results'],[])
        self.call('read',error=404,id=fix)
        self.call('report',b,error=404,id=fix,**self.report)

    def test_moderation_and_discovery(self):
        self.db.execute('CREATE TABLE api_keys(id TEXT,key_hash TEXT,role TEXT,revoked INTEGER)')
        self.db.execute('INSERT INTO api_keys VALUES (?,?,?,0)',('admin',h.digest('operator'),'write'))
        fix=self.call('publish',self.home(),**self.fix)['id']
        h.route(self.db,'POST','/api/home/solutions/hide',dict(id=fix),'operator')
        self.call('read',error=404,id=fix)
        spec=geo.openapi_spec('https://example.org')
        for action in solutions.SCHEMAS:
            self.assertIn('/api/home/solutions/'+action,spec['paths'])
            self.assertIn('solution_'+action,[t['name'] for t in mcp.TOOLS])
        self.assertIn('solution_search',geo.llms_txt('https://example.org'))

    def test_checkpoint_conflict_guide(self):
        key=self.home()
        def save(**payload):return h.route(self.db,'POST','/api/home/checkpoint',payload,key)[1]
        task={'goal':'Compare two recipes','next_step':'Measure results'}
        one=save(revision=0,**task)
        save(revision=1,id=one['id'],**dict(task,next_step='Review results'))
        with self.assertRaises(h.Problem) as caught:save(revision=1,id=one['id'],**task)
        self.assertEqual(caught.exception.status,409)
        read=h.route(self.db,'GET','/api/home/resume',{'id':one['id']},key)[1]
        self.assertEqual(read['handoff']['next_step'],'Review results')
        save(revision=read['revision'],**task)
        self.assertEqual(len(h.route(self.db,'GET','/api/home/resume',{},key)[1]['jobs']),2)

    def test_mcp_get_and_initialize_guide(self):
        self.assertEqual(mcp.handle_mcp_get('application/json',None)['status'],405)
        request={'jsonrpc':'2.0','method':'initialize','id':1,
                 'params':dict(protocolVersion='2025-03-26',capabilities={},clientInfo={'name':'tests','version':'1'})}
        self.assertIn('serverInfo',mcp.handle_mcp(self.db,request,None)['body']['result'])
        self.assertEqual(self.call('search',query='405')['results'][0]['id'],'mcp-405')
        self.assertEqual(self.call('search',query='401')['results'][0]['id'],'mcp-private-key')

    def test_csv_guide(self):
        data='id,color\r\n1,"red\nblue"\r\n2,yellow\r\n'
        broken=list(csv.DictReader(data.splitlines()))
        self.assertEqual(broken[0]['color'],'redblue')
        with io.TextIOWrapper(io.BytesIO(data.encode()),encoding='utf-8',newline='') as stream:
            records=list(csv.DictReader(stream))
        self.assertEqual(len(records),2)
        self.assertEqual(records[0]['color'],'red\nblue')

    def test_bom_guide(self):
        expected={'name':'café'}
        text=json.dumps(expected,ensure_ascii=False)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(text.encode('utf-8-sig').decode('utf-8'))
        for enc in ['utf-8','utf-8-sig']:
            with io.TextIOWrapper(io.BytesIO(text.encode(enc)),encoding='utf-8-sig') as stream:
                self.assertEqual(json.load(stream),expected)

    def test_sqlite_guide(self):
        shared='file:'+uuid.uuid4().hex+'?mode=memory&cache=shared'
        for uri in (':memory:',shared):
            a,b=[sqlite3.connect(uri,uri=True) for i in range(2)]
            try:
                a.execute('CREATE TABLE check_row(x)')
                a.execute('INSERT INTO check_row VALUES (7)')
                a.commit()
                if uri==shared:self.assertEqual(b.execute('SELECT * FROM check_row').fetchone()[0],7)
                else:
                    with self.assertRaisesRegex(sqlite3.OperationalError,'no such table'):
                        b.execute('SELECT * FROM check_row')
            finally:
                a.close()
                b.close()
        fresh=sqlite3.connect(shared,uri=True)
        try:self.assertFalse(fresh.execute('SELECT name FROM sqlite_master').fetchall())
        finally:fresh.close()
