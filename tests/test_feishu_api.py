"""Exercise the same API, publisher and worker as a meeting with synthetic recipients."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live.source_reader import DemoResearcher
from live.workbench_contracts import Decisions, NewMeeting, NewQuestion, Utterance
from tests.workbench_search_fixture import create_app


class SyntheticFeishu:
    def __init__(self):
        self.created = []
        self.sent = []
        self.delivered = threading.Event()

    def status(self, verify=True):
        return dict(available=True, version='1.0.100', configured=True, connected=True,
                    account_key='fixture-user', account_name='合成用户', message='已授权')

    def validate_folder(self, value):
        return {'token': 'fldcnFixture', 'name': '合成资料'}

    def validate_chat(self, chat_id):
        return {'id': chat_id, 'name': '合成通知群'}

    def search_chats(self, query):
        return [self.validate_chat('oc_00000000000000000000000000000000')]

    def create_document(self, folder_token, title, markdown):
        self.created.append((folder_token, title, markdown))
        return {'document_id': 'SyntheticDoc', 'url': 'https://example.feishu.cn/docx/SyntheticDoc'}

    def send_message(self, chat_id, text, idempotency_key):
        self.sent.append((chat_id, text, idempotency_key))
        self.delivered.set()
        return {'message_id': 'om_synthetic'}


class FeishuMeetingIntegration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cli = SyntheticFeishu()
        self.app = create_app(root / 'workspace.sqlite3', {'TESTING': True, 'WORKBENCH_ROOT': root / 'meetings',
                              'WORKBENCH_FEISHU_CLIENT': self.cli,
                              'WORKBENCH_CAPABILITIES': {'model_enabled': True, 'search_enabled': True, 'debounce_seconds': 0}})
        self.client = self.app.test_client()
        self.wb = self.app.extensions['workbench']
        users = self.wb.store.seed(fixture=True)['members']
        self.owner = self.wb.store.authenticate(users[0]['token'])
        self.agent = self.wb.store.authenticate(users[-1]['token'])
        self.headers = {'Authorization': 'Bearer ' + users[0]['token']}
        self.member_headers = {'Authorization': 'Bearer ' + users[1]['token']}
        self.base = '/live/v2/feishu/'

    def configure(self):
        ss = self.client.get(self.base + 'settings', headers=self.headers).json['settings']
        self.assertFalse(ss['enabled'])
        group = self.client.post(self.base + 'chats', headers=self.headers, json={'query': '合成'}).json['items'][0]
        response = self.client.put(self.base + 'settings', headers=self.headers, json={
            'revision': ss['revision'], 'enabled': True, 'folder': 'fldcnFixture',
            'chat_id': group['id'], 'chat_name': '不采信客户端名称'})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['settings']['chat_name'], '合成通知群')
        return response.json['settings']

    def test_local_saved_research_is_delivered_during_meeting(self):
        self.configure()
        worker = self.app.extensions['feishu_worker']
        # A timeout cannot rescue missed enqueue notifications during this test.
        worker.poll_interval = 60
        worker.start()
        self.addCleanup(worker.close)
        meeting = self.wb.create(self.owner, NewMeeting(title='合成飞书验收', data_scope='synthetic'))
        self.wb.question(self.owner, meeting['id'], NewQuestion(title='合成研究问题', public_query='synthetic workflow'))
        work = self.wb.claim(self.agent)
        result = DemoResearcher().run(dict(work['meeting'], mode='demo'), work['question'], lambda _: None)
        question = self.wb.finish(self.agent, work, result)
        self.assertTrue(question['artifact_id'])
        self.assertTrue(self.cli.delivered.wait(8), '保存后的文档没有送达独立工作线程')
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            jobs = self.client.get(self.base + 'settings', headers=self.headers).json['jobs']
            if jobs and jobs[0]['state'] == 'sent':
                break
            time.sleep(.005)
        self.assertEqual(jobs[0]['state'], 'sent')
        self.assertEqual(len(self.cli.created), 1)
        self.assertIn(result['brief']['short_answer'], self.cli.created[0][2])
        self.assertIn(jobs[0]['url'], self.cli.sent[0][1])
        self.assertNotEqual(self.wb.snapshot(self.owner, meeting['id'])['meeting']['state'], 'ended')

    def test_repeated_detection_never_promotes_delivery_authority(self):
        self.configure()
        for second in ('查证公开文档的更新策略', '查证公开文档的更新策略和具体步骤'):
            mid = self.wb.create(self.owner, NewMeeting(title='合成复核', data_scope='synthetic'))['id']
            self.wb.utterance(self.owner, mid, Utterance(text='请介绍公开文档的更新策略'))
            self.wb.utterance(self.owner, mid, Utterance(text='也查一下公开文档的更新策略'))
            work = self.wb.coordinator_work(self.agent, lane='realtime')
            actions = [dict(kind=kind, title=title, evidence_need='public', public_query='synthetic workflow',
                            source_refs=[dict(segment_id=seg['id'], revision=seg['revision'])])
                       for (kind, title), seg in zip([('candidate', '查证公开文档的更新策略'),
                                                       ('create_question', second)], work['segments'][-2:])]
            self.wb.commit_decisions(self.agent, work, Decisions(actions=actions))
            work = self.wb.claim(self.agent)
            self.assertEqual(work['question']['initial_request_kind'], 'inferred')
            self.assertEqual(work['question']['request_kind'], 'explicit')
            result = DemoResearcher().run(dict(work['meeting'], mode='demo'), work['question'], lambda _: None)
            q = self.wb.finish(self.agent, work, result)
            self.assertTrue(q['artifact_id'])
            self.assertFalse(self.wb.feishu_sync.process_one())
            self.assertEqual(self.cli.created, [])
        cfg = self.client.get(self.base + 'settings', headers=self.headers).json
        self.assertEqual(len(cfg['pending']['items']), 2)
        jid = cfg['pending']['items'][0]['id']
        path = self.base + 'jobs/' + jid
        preview = self.client.post(path + '/preview', headers=self.headers, json={}).json
        self.assertIn('合成复核', preview['title'])
        self.assertEqual(preview['folder'], '合成资料')
        self.assertEqual(preview['chat'], '合成通知群')
        self.assertIn(result['brief']['short_answer'], preview['body'])
        self.assertEqual(self.cli.created, [])
        confirm = {'fingerprint': preview['fingerprint']}
        for extra in ({'chat_id': 'other'}, {'content': 'other'}):
            self.assertEqual(self.client.post(path+'/confirm', headers=self.headers, json={**confirm, **extra}).status_code, 400)
        for status in (200, 409):
            self.assertEqual(self.client.post(path+'/confirm', headers=self.headers, json=confirm).status_code, status)
        self.wb.feishu_sync.process_one()
        self.wb.feishu_sync.process_one()
        self.assertEqual(len(self.cli.created), 1)
        self.assertEqual(self.cli.created[0], (preview['folder_token'], preview['title'], preview['body']))
        self.assertEqual(len(self.cli.sent), 1)
        self.assertEqual(self.cli.sent[0][0], preview['chat_id'])
        self.assertEqual(self.cli.sent[0][1], preview['message'].replace('【新建文档链接】', 'https://example.feishu.cn/docx/SyntheticDoc'))

    def test_model_scope_change_needs_new_review_even_on_an_explicit_question(self):
        self.configure()
        mid = self.wb.create(self.owner, NewMeeting(title='合成改题', data_scope='synthetic'))['id']
        self.wb.utterance(self.owner, mid, Utterance(text='请查一下公开版文档的更新时间。'))
        first = self.wb.coordinator_work(self.agent, lane='realtime')
        self.wb.commit_decisions(self.agent, first, Decisions(actions=[
            dict(kind='create_question', title='公开版文档的更新时间', evidence_need='public',
                 public_query='workflow public', source_refs=[dict(segment_id=first['segments'][-1]['id'], revision=1)])]))
        self.wb.utterance(self.owner, mid, Utterance(text='另一个问题是发行版的更新周期。'))
        second = self.wb.coordinator_work(self.agent, lane='realtime')
        self.wb.commit_decisions(self.agent, second, Decisions(actions=[
            dict(kind='revise_question', question_id=second['questions'][0]['id'], scope_changed=True,
                 title='发行版的更新周期', evidence_need='public', public_query='workflow release',
                 source_refs=[dict(segment_id=second['segments'][-1]['id'], revision=1)])]))
        work = self.wb.claim(self.agent)
        self.assertEqual(work['question']['initial_request_kind'], 'explicit')
        self.assertTrue(work['question']['feishu_review_required'])
        result = DemoResearcher().run(dict(work['meeting'], mode='demo'), work['question'], lambda _: None)
        self.wb.finish(self.agent, work, result)
        self.assertFalse(self.wb.feishu_sync.process_one())
        self.assertEqual(len(self.wb.feishu_sync.pending(self.owner, 0)['items']), 1)
        self.assertEqual(self.cli.created, [])

    def test_delete_replaces_jobs_with_short_lived_receipts_and_no_more_notifications(self):
        self.configure()
        mid = self.wb.create(self.owner, NewMeeting(title='合成删除测试', data_scope='synthetic'))['id']
        self.wb.question(self.owner, mid, NewQuestion(title='合成查证项目', public_query='synthetic example'))
        work = self.wb.claim(self.agent)
        result = DemoResearcher().run(dict(work['meeting'], mode='demo'), work['question'], lambda _: None)
        self.wb.finish(self.agent, work, result)
        self.assertTrue(self.wb.feishu_sync.process_one())  # document receipt, notification still queued
        job = self.client.get(self.base+'settings', headers=self.headers).json['jobs'][0]
        path = '/live/v2/meetings/' + mid
        self.assertEqual(self.client.delete(path, headers=self.member_headers, json={'confirmation': mid}).status_code, 403)
        with patch("live.workbench.shutil.rmtree", side_effect=PermissionError("synthetic cleanup unavailable")):
            response = self.client.delete(path, headers=self.headers, json={'confirmation': mid})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json['code'], 'meeting_deletion_fenced')
        cfg = self.client.get(self.base+'settings', headers=self.headers).json
        self.assertEqual(cfg['jobs'], [])
        self.assertEqual(len(cfg['deleted_receipts']), 1)
        receipt = cfg['deleted_receipts'][0]
        self.assertEqual(set(receipt), {'id', 'document', 'message', 'deleted_at', 'expires_at'})
        self.assertEqual((receipt['document'], receipt['message']), ('received', 'stopped'))
        self.assertEqual(receipt['expires_at'] - receipt['deleted_at'], 7*86400)
        with self.wb.store.read_transaction() as db:
            stored = self.wb.store._get(db, 'wb_feishu_deleted_receipt', job['id'])
            self.assertEqual(set(stored), set(receipt) | {'project_id'})
        self.assertFalse(self.wb.feishu_sync.process_one())
        self.assertEqual(self.cli.sent, [])
        self.assertEqual(self.client.post(self.base+'jobs/'+job['id']+'/retry', headers=self.headers, json={}).status_code, 404)
        manage = self.base + 'deleted-receipts/' + job['id']
        for action in ('close', 'clear'):
            self.assertEqual(self.client.post(manage+'/'+action, headers=self.member_headers, json={}).status_code, 403)
        closed = self.client.post(manage+'/close', headers=self.headers, json={}).json['deleted_receipts'][0]
        self.assertIn('closed_at', closed)
        self.assertEqual(closed['message'], 'stopped')
        self.assertEqual(self.client.post(manage+'/clear', headers=self.headers, json={}).json['deleted_receipts'], [])
        self.assertEqual(self.client.delete(path, headers=self.headers, json={'confirmation': mid}).status_code, 200)
        self.assertEqual(self.client.get(self.base+'settings', headers=self.headers).json['deleted_receipts'], [])
        self.assertEqual(self.client.get(path+'/snapshot', headers=self.headers).status_code, 404)

    def test_routes_require_owner_and_valid_origin(self):
        for route in ('settings', 'status', 'pending'):
            self.assertEqual(self.client.get(self.base + route).status_code, 401)
            self.assertEqual(self.client.get(self.base + route, headers=self.member_headers).status_code, 403)
        for route in ('test', 'folder', 'auth/start', 'auth/poll', 'chats', 'jobs/abc/retry',
                      'jobs/abc/preview', 'jobs/abc/confirm', 'jobs/abc/dismiss'):
            self.assertEqual(self.client.post(self.base + route, headers=self.member_headers, json={}).status_code, 403)
        self.assertEqual(self.client.post(self.base + 'test', headers={**self.headers, 'Origin': 'https://example.org'}, json={}).status_code, 403)
        self.assertEqual(self.cli.created, [])
