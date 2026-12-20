"""Duplicate review API, durability, optimistic concurrency, privacy and bounded downloads."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import csv
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import (batch_duplicates, batch_history, database, duplicate_review, quality_index,
                     result_exports, result_revisions, storage_cleanup)
from backend.database import DuplicateDecision, DuplicateReview, ParseTask


_PREFIX = '/results/duplicates/'


def change(index, status):
    return {'index':index, 'status':status}


class DuplicateReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, HISTORY_FILE_DIR=str(root/'files')))
        self.engine = create_engine(f'sqlite:///{root/"review.db"}', connect_args={'check_same_thread':False})
        self.addCleanup(self.engine.dispose)
        with self.engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        database.initialize_schema(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        self.client = self.enterContext(api_client(self.app))
        self.items = [{'task_id':key, 'version':0} for key in ('one','two','skip')]
        self.fields = ['ID','Month']
        self.base = dict(items=self.items, fields=self.fields)
        self.add('one', [{'ID':0, 'Month':'May', 'City':'North'}, {'ID':0, 'Month':'May', 'City':'East'},
                         {'ID':1, 'Month':'June'}, {'ID':0, 'Month':''}])
        self.add('two', [{'month':'May', 'id':0, 'City':'South'}, {'month':'June', 'id':1},
                         {'month':'May', 'id':0, 'City':'West'}])
        self.add('skip', {'mode':'fields','fields':{'api_key':'private'}})
        self.addCleanup(quality_index.clear)

    def add(self, key, data):
        if isinstance(data, list):
            data = {'mode':'rows','rows':data}
        with self.factory.begin() as db:
            db.add(ParseTask(task_id=key, file_name=key+'.txt', status='completed',
                             result_json=json.dumps(data,ensure_ascii=False)))

    def post(self, action, expected=200, **params):
        response = self.client.post(_PREFIX + action, json={**self.base,**params})
        self.assertEqual(response.status_code, expected, (action,response.text[:300]))
        self.assertIn('no-store',response.headers['cache-control'])
        return response

    def groups(self, **args):
        return self.post('groups',**args).json()

    def decide(self, info, *changes, group=0, expected=200):
        return self.post('decide',expected, group=group, snapshot=info['snapshot'],
                         revision=info['revision'], changes=list(changes)).json()

    def test_groups_and_noncontiguous_detail_are_paged_with_a_reference_row(self):
        summary = self.groups(limit=1)
        self.assertEqual((summary['files'],summary['skipped'],summary['total'],summary['rows']), (2,1,2,6))
        self.assertEqual(summary['groups'], [dict(group=0,task_id='one',row=0,size=4,kept=0,ignored=0)])
        with patch.object(batch_duplicates, '_scan',side_effect=AssertionError('repeated scan')), \
                patch.object(result_revisions, 'load_result',side_effect=AssertionError('full document')):
            again = self.groups(offset=1, fields=['month',' ＩＤ '])
            self.assertEqual(summary['snapshot'], again['snapshot'])
            self.assertEqual(again['groups'][0]['size'],2)
            reply = self.post('detail',snapshot=summary['snapshot'],group=0,offset=2,limit=2).json()
            self.assertEqual(reply['total'],4)
            self.assertEqual(reply['first']['values'],['0','May','North'])
            self.assertEqual([(m['task_id'],m['row'],m['index'],m['values'][-1]) for m in reply['rows']],
                             [('two',0,2,'South'),('two',2,3,'West')])
            self.assertFalse(reply['truncated'])
            self.assertEqual(self.groups(offset=2**63-1)['groups'],[])
            self.assertEqual(self.post('detail',snapshot=summary['snapshot'],group=0,offset=9).json()['rows'],[])

    def test_marker_only_commit_reuses_the_index_but_unexpected_writes_do_not(self):
        info = self.groups()
        with patch.object(batch_duplicates, '_scan', side_effect=AssertionError('unnecessary scan')):
            info = self.decide(info, change(0, 'keep'), change(2, 'ignore'))
            info = self.decide(info, change(0, 'ignore'), change(2, 'pending'))
            self.assertEqual(self.groups()['ignored'], 1)
            self.post('detail', snapshot=info['snapshot'], group=0)
        with self.engine.begin() as conn:
            conn.exec_driver_sql("""
                CREATE TRIGGER external_change AFTER UPDATE ON duplicate_reviews
                BEGIN
                    UPDATE parse_tasks SET result_json=replace(result_json,'North','West') WHERE task_id='one';
                END
            """)
        self.decide(info, change(1, 'keep'))
        fresh = self.groups()
        self.assertNotEqual(fresh['snapshot'], info['snapshot'])
        self.assertEqual((fresh['kept'], fresh['ignored'], fresh['revision']), (0, 0, 0))

    def test_durable_status_is_scoped_and_does_not_modify_the_document(self):
        before = self.client.get('/export/json?task_id=one').json()
        summary = self.groups()
        marked = self.decide(summary,change(0,'keep'),change(3,'ignore'))
        self.assertEqual((marked['revision'],marked['kept'],marked['ignored']),(1,1,1))
        quality_index.clear()
        self.engine.dispose()
        database.initialize_schema(self.engine)
        with api_client(self.app) as other:
            restored = other.post(_PREFIX+'groups', json=self.base).json()
            self.assertEqual((restored['revision'],restored['kept'],restored['ignored']),(1,1,1))
            view = other.post(_PREFIX+'detail',json=dict(self.base,snapshot=restored['snapshot'],group=0)).json()
            self.assertEqual([m['status'] for m in view['rows']],['keep','pending','pending','ignore'])
        self.assertEqual(self.groups(fields=['ID'])['revision'],0)
        self.assertEqual(self.groups(items=self.items[::-1])['revision'],0)
        self.assertEqual(self.groups(fields=[])['revision'],0)
        self.decide(summary,change(0,'ignore'),expected=409)
        self.decide(marked, change(0,'pending'))
        self.assertEqual(self.groups()['groups'][0]['kept'],0)
        with self.factory() as db:
            self.assertEqual(len(db.scalars(select(DuplicateDecision)).all()),1)
            self.assertIsNone(db.get(database.ResultRevision,'one'))
        self.assertEqual(self.client.get('/export/json?task_id=one').json(),before)

    def test_replacement_with_same_version_and_rollback_do_not_inherit_marks(self):
        snapshot = self.groups()
        old = self.decide(snapshot,change(0,'ignore'))
        # Simulate an external replacement. Even legacy HTTP /save advances the revision.
        with self.factory.begin() as db:
            db.get(ParseTask, 'two').result_json = json.dumps({
                'mode': 'rows', 'rows': [{'id': 0, 'Month': 'May', 'City': 'updated'}]})
        new = self.groups()
        self.assertNotEqual(old['snapshot'],new['snapshot'])
        self.assertEqual(new['ignored'],0)
        self.decide(old,change(1,'keep'),expected=409)
        self.post('detail',409,snapshot=old['snapshot'],group=0)
        self.decide(new, change(0,'keep'))
        self.client.post('/results/revisions',json={'items':[dict(task_id='one',version=0,
            changes=[dict(row=0,field='City',value='update')],review_delta={'pending':[0]})]}).raise_for_status()
        self.assertEqual(self.post('groups',409).headers['x-a23-stale-index'],'0')
        self.client.post('/results/restore',json={'items':[dict(task_id='one',version=1)]}).raise_for_status()
        self.items[0]['version'] = 2
        restored = self.groups()
        self.assertEqual(restored['revision'],0)
        self.assertNotEqual(restored['snapshot'],new['snapshot'])

    def test_startup_prunes_only_superseded_unreferenced_reviews_after_a_successful_save(self):
        review = self.groups()
        self.decide(review, change(0, 'keep'))
        prior = review['snapshot']
        # Simulate pre-upgrade metadata. Only another successful decision can bind it.
        aged = database._naive_utc_now() - timedelta(days=91)
        with self.factory.begin() as db:
            record = db.get(DuplicateReview, prior)
            record.selection_hash = record.tasks_json = None
            record.updated_at = aged
        self.assertEqual(self.groups()['kept'], 1)
        self.decide(self.groups(), change(1, 'ignore'))
        self.base['fields'] = ['ID']
        independent = self.decide(self.groups(), change(0, 'keep'))['snapshot']
        self.base['fields'] = ['month', 'id']
        self.client.post('/results/revisions', json={'items': [dict(
            task_id='one', version=0, changes=[dict(row=0, field='City', value='New')])]}).raise_for_status()
        self.items[0]['version'] = 1
        latest = self.groups()
        # Neither querying a new version nor a rejected decision retires its predecessor.
        self.decide(latest, change(100, 'ignore'), expected=400)
        with self.factory() as db:
            prior_row = db.get(DuplicateReview, prior)
            self.assertIsNone(prior_row.superseded_at)
            self.assertEqual(json.loads(prior_row.tasks_json), [['one', 0], ['two', 0], ['skip', 0]])
            self.assertNotEqual(prior_row.selection_hash, db.get(DuplicateReview, independent).selection_hash)
        self.decide(latest, change(0, 'ignore'))
        with self.factory.begin() as db:
            old = db.get(DuplicateReview, prior)
            self.assertIsNotNone(old.superseded_at)
            old.updated_at = old.superseded_at = aged
            db.get(DuplicateReview, latest['snapshot']).updated_at = aged
        with api_client(self.app) as other:
            kept = other.post(_PREFIX + 'groups', json=self.base).json()
            self.assertEqual((kept['revision'], kept['ignored']), (1, 1))
        with self.factory() as db:
            self.assertIsNone(db.get(DuplicateReview, prior))
            self.assertIsNone(db.get(DuplicateReview, independent).superseded_at)
            self.assertCountEqual(db.scalars(select(DuplicateDecision.snapshot)), [latest['snapshot'], independent])
            self.assertEqual(db.get(database.ResultRevision, 'one').version, 1)
        self.decide(review, change(0, 'keep'), expected=409)

    def test_decision_validates_entire_request_and_rolls_back_database_failures(self):
        info = self.groups()
        for changes in ([],[change(0,'keep'),change(1,'unknown')],[change(1,'ignore')]*2,
                        [change(0,'keep'),change(4,'keep')],[change(True,'keep')],[change(-1,'keep')],
                        [{'index':0,'status':'keep','row':1}],[change(0,'keep')]*101):
            self.decide(info,*changes,expected=400)
        marked = self.decide(info,change(0,'keep'))
        with patch.object(duplicate_review,'_counts',side_effect=OperationalError('path','key',Exception('private'))):
            reply = self.decide(marked, change(0,'ignore'), expected=503)
            self.assertNotIn('private',str(reply))
        self.assertEqual(self.groups()['revision'],1)
        self.assertEqual(self.groups()['kept'],1)
        with self.factory() as db:
            task = db.get(ParseTask,'one')
            task.file_name = 'pending.txt'
            with self.assertRaises(HTTPException):
                duplicate_review.handle(db,'decide',dict(self.base, snapshot=info['snapshot'],revision=1,
                                                         group=0, changes=[change(1,'keep')]))
            self.assertTrue(db.dirty)
        self.assertEqual(self.engine.pool.checkedout(),0)

    def test_only_decisions_reserve_the_wal_writer_before_reading_the_index(self):
        # Probe the lock at the actual group lookup. An unrelated commit
        # here would make a deferred reader fail with SQLITE_BUSY_SNAPSHOT.
        lookup = batch_duplicates.group_index
        reserved = []

        def probe(*args, **kwargs):
            index = lookup(*args, **kwargs)
            connection = sqlite3.connect(self.engine.url.database, timeout=0)
            try:
                connection.execute('SELECT count(*) FROM duplicate_reviews').fetchone()
                try:
                    connection.execute('BEGIN IMMEDIATE')
                except sqlite3.OperationalError as exc:
                    self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    reserved.append(True)
                else:
                    reserved.append(False)
                    connection.rollback()
            finally:
                connection.close()
            return index

        with patch.object(batch_duplicates, 'group_index', probe):
            info = self.groups()
            self.decide(info, change(1, 'keep'))
            self.decide(info, change(1, 'ignore'), expected=409)
            self.assertEqual(self.groups()['kept'], 1)
        self.assertEqual(reserved, [False, True, True, False])

    def test_simultaneous_writers_only_one_can_claim_the_same_revision(self):
        for version in (0,1):
            snapshot = self.groups()['snapshot']
            barrier = Barrier(2,timeout=10)
            def submit(status):
                with self.factory() as db:
                    barrier.wait()
                    try:
                        duplicate_review.handle(db,'decide',dict(self.base, snapshot=snapshot,group=0,
                                                revision=version,changes=[change(1,status)]))
                    except HTTPException as exc:
                        return exc.status_code
                    return 200
            with ThreadPoolExecutor(max_workers=2) as workers:
                self.assertEqual(sorted(workers.map(submit, ('keep','ignore'))),[200,409])
            summary = self.groups()
            self.assertEqual(summary['revision'],version+1)
            self.assertEqual(summary['kept']+summary['ignored'],1)
        self.assertEqual(self.engine.pool.checkedout(),0)

    def test_safe_member_details_and_coordinate_only_exports(self):
        for key in ('secretA','secretB'):
            self.add(key,[{'=Invoice':'123', 'api_key':'opaque', 'path':r'C:\private\folder\test',
                           'Description':'Bearer short', 'extra':'/mnt/private/x', 'source_file':'internal.xlsx',
                           'memo':{'quote':'private evidence','value':'visible'}, 'Note':'=1+1',
                           'Other':'x'*750, 'complex':{'value':['hidden']}, 'refresh_token':'opaque',
                           'AKIA1234567890ABCDEF':'opaque', 'user_secret':'opaque'}])
        self.base = dict(items=[dict(task_id=k,version=0) for k in ('secretA','secretB')],fields=['=Invoice'])
        info = self.groups()
        detail = self.post('detail',group=0,snapshot=info['snapshot'])
        self.assertTrue(detail.json()['truncated'])
        self.assertIn('visible',detail.text)
        self.assertIn('[Redacted]',detail.text)
        self.assertNotIn('x'*513,detail.text)
        marked = self.decide(info,change(0,'keep'),change(1,'ignore'))
        params = dict(snapshot=info['snapshot'],revision=marked['revision'])
        self.post('export',409,snapshot=info['snapshot'],revision=0,format='json')
        csv_file = self.post('export',**params, format='csv')
        self.assertTrue(csv_file.content.startswith(b'\xef\xbb\xbf'))
        records = list(csv.DictReader(io.StringIO(csv_file.content.decode('utf-8-sig'))))
        self.assertEqual(records[0]['fields'],"'=invoice")
        self.assertEqual([r['status'] for r in records[1:]],['keep','ignore'])
        data = self.post('export',**params,format='json')
        self.assertEqual(data.json()['summary'],dict(files=2,skipped=0,total=1,rows=2,kept=1,ignored=1,
                                                     pending=0,fields=['=invoice']))
        self.assertEqual(data.json()['records'],[dict(group=1,task=1,row=1,status='keep'),
                                                 dict(group=1,task=2,row=1,status='ignore')])
        for output in (data,csv_file):
            self.assertIn('attachment',output.headers['content-disposition'])
            self.assertNotIn('secretA',output.text)
            self.assertNotIn('visible',output.text)
            self.assertNotIn(info['snapshot'],output.text)
        for reply in (detail,csv_file,data):
            for private in ('opaque','private','internal.xlsx','api_key','bearer','hidden','akia1234567890'):
                self.assertNotIn(private, reply.text.lower())
        with patch.dict(os.environ,A23_DUPLICATE_EXPORT_MAX_ROWS='1'):
            self.post('export',413,**params,format='csv')
        self.assertEqual(self.engine.pool.checkedout(),0)

    def test_large_report_spills_to_disk_and_cleans_up_even_on_disconnect(self):
        # Force a real disk spill while keeping the fixture small.
        created = []
        def small_spool(**kwargs):
            stream = self.enterContext(tempfile.SpooledTemporaryFile(**{**kwargs, 'max_size': 50}))
            created.append(stream)
            return stream
        with patch.object(result_exports, 'SpooledTemporaryFile', small_spool):
            info = self.groups()
            for fmt in ('json', 'csv'):
                self.post('export', snapshot=info['snapshot'], revision=0, format=fmt)
                self.assertTrue(created[-1].closed)
            def failed(*args):
                yield dict(group=1, task=1, row=1, status='pending')
                raise OSError('disk full')
            with patch.object(duplicate_review, '_records', failed):
                self.post('export', 503, snapshot=info['snapshot'], revision=0, format='csv')
            self.assertTrue(created[-1].closed)
            with self.factory() as db:
                report = duplicate_review.handle(db, 'export', dict(
                    self.base, snapshot=info['snapshot'], revision=0, format='json'))
                self.assertFalse(db.in_transaction())
            async def disconnect(*args):
                raise RuntimeError('disconnected')
            with self.assertRaisesRegex(RuntimeError, 'disconnected'):
                asyncio.run(report({'type': 'http', 'asgi': {'spec_version': '2.4'}}, disconnect, disconnect))
            self.assertTrue(created[-1].closed)
        self.assertFalse(list(storage_cleanup.temp_dir().iterdir()))

    def test_validation_auth_and_no_export_after_failure(self):
        info = self.groups()
        with api_client(self.app, authenticated=False) as denied:
            for action in ('groups','detail','decide','export'):
                self.assertEqual(denied.post(_PREFIX+action,content=b'{').status_code,401)
        for bad in (dict(limit=True),dict(limit=101),dict(offset=-1),dict(offset=2**63),dict(unknown=1)):
            self.post('groups',400,**bad)
        for group in (False,-1,2,{},'0'):
            self.post('detail',400,group=group,snapshot=info['snapshot'])
        for fmt in ('xlsx',None,[],1):
            self.post('export',400,snapshot=info['snapshot'],revision=0,format=fmt)
        for raw in ('0','-1','1000001','9'*5000):
            with patch.dict(os.environ,A23_DUPLICATE_EXPORT_MAX_ROWS=raw):
                self.assertEqual(duplicate_review.export_limit(),1_000_000)
        for version in ('1',True,2**63):
            self.post('export',400,snapshot=info['snapshot'],revision=version,format='csv')
        with patch.object(duplicate_review, '_records', side_effect=OSError('private')):
            reply = self.post('export',503,snapshot=info['snapshot'],revision=0,format='json')
            self.assertNotIn('private',reply.text)
            self.assertNotIn('content-disposition',reply.headers)
        self.assertFalse(list(storage_cleanup.temp_dir().iterdir()))
        with self.factory() as db:
            self.assertIsNone(db.get(DuplicateReview,info['snapshot']))
        self.assertEqual(self.engine.pool.checkedout(),0)
