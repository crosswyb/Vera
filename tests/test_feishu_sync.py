"""Feishu outbox delivery boundaries, using temporary SQLite and synthetic receipts."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from live.artifact_writer import digest
from live.feishu_receipts import RECEIPT, fence_deleted_meeting, finish_detached, list_receipts, manage_receipt
from live.feishu_cli import FeishuError
from live.feishu_sync import FeishuSync, JOB
from live.store import LiveError, LiveStore


class DeliveryQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = LiveStore(Path(temp.name) / 'state')
        members = self.store.seed(fixture=True)['members']
        self.owner = self.store.authenticate(members[0]['token'])
        self.member = self.store.authenticate(members[1]['token'])
        self.cli = Mock()
        self.cli.status.return_value = dict(connected=True, account_key='fixture', account_name='合成账号')
        self.cli.validate_folder.side_effect = lambda token: dict(token=token, name='测试文件夹')
        self.cli.validate_chat.side_effect = lambda cid: dict(id=cid, name='测试群')
        self.cli.create_document.return_value = {'document_id':'synthetic', 'url':'https://example.feishu.cn/docx/synthetic'}
        self.cli.send_message.return_value = {'message_id':'om_synthetic'}
        self.sync = FeishuSync(self.store, self.cli)
        self.meeting = dict(id='M', project_id=self.owner['project_id'], state='active', title='合成会议',
                            data_scope='synthetic', generation=1, permissions={'updated_at': 123})
        self.question = dict(id='Q', title='合成问题', state='insufficient', version=1, generation=1,
                             initial_request_kind='explicit', request_kind='explicit', origin='manual',
                             artifact_id='D', project_id=self.owner['project_id'], meeting_id='M',
                             result={'brief': {'short_answer':'需要原文才能确定'}})
        self.doc = dict(id='D', state='saved', hash=digest('合成查证正文。'), meeting_id='M',
                        question_id='Q', meeting_generation=1, question_version=1, question_generation=1, content='合成查证正文。')

    def configure(self, enabled=True, folder='original', chat='oc_synthetic'):
        settings = self.sync.settings(self.owner)
        return self.sync.save(self.owner, dict(revision=settings['revision'], enabled=enabled, folder=folder, chat_id=chat))

    def publish(self):
        with self.store.transaction() as db:
            for kind, value in [('wb_meeting', self.meeting), ('wb_question', self.question), ('wb_document', self.doc)]:
                self.store._put(db, kind, value['id'], value)
            self.sync.enqueue_saved(db, self.meeting, self.question, self.doc)

    def latest(self):
        return self.sync.recent(self.owner)[0]

    def test_automatic_wakeup_only_after_visible_commit_and_never_on_rollback(self):
        self.configure()
        observed = []
        self.sync.on_work_available = lambda: observed.append(self.sync.recent(self.owner))
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as db:
                self.sync.enqueue_saved(db, self.meeting, self.question, self.doc)
                raise RuntimeError("rollback")
        self.assertEqual(observed, [])
        self.publish()
        self.assertEqual(len(observed), 1)
        self.assertEqual([job["state"] for job in observed[0]], ["queued"])

    def pending_card(self):
        self.configure()
        self.question.update(origin='coordinator', initial_request_kind='inferred', request_kind='inferred')
        self.publish()
        self.assertEqual(self.latest()['state'], 'awaiting')
        return self.latest()['id']

    def confirm(self, jid):
        preview = self.sync.review(self.owner, jid)
        self.sync.review(self.owner, jid, confirmation=preview['fingerprint'])
        return preview

    def change(self, kind, key, **changes):
        with self.store.transaction() as db:
            item = self.store._get(db, kind, key)
            self.store._put(db, kind, key, {**item, **changes})

    def test_permission_history_keeps_original_manual_approval_then_notification_only(self):
        jid = self.pending_card()
        first = self.confirm(jid)
        original = self.latest()['approvals'][0]
        self.assertEqual(original['at'], self.latest()['confirmed_at'])
        self.assertEqual((original['kind'], original['actor'], original['confirmation']),
                         ('manual', self.owner['id'], first['fingerprint']))
        self.sync.process_one()
        self.cli.send_message.side_effect = FeishuError('合成拒绝', 'permission')
        self.sync.process_one()
        self.rerun()
        self.assertEqual(self.latest()['approvals'], [original])
        second = self.confirm(jid)
        history = self.latest()['approvals']
        self.assertEqual(history[0], original)
        self.assertEqual([(entry['kind'], entry['stage']) for entry in history],
                         [('manual', 'document'), ('manual', 'message')])
        self.assertEqual(history[1]['confirmation'], second['fingerprint'])
        self.assertNotEqual(first['fingerprint'], second['fingerprint'])
        self.cli.create_document.assert_called_once()

    def test_cleanup_only_owns_jobs_in_the_deleted_project(self):
        with self.store.transaction() as db:
            other = dict(id='synthetic-other', project_id='other-project', meeting_id='M',
                         stage='document', state='queued')
            self.store._put(db, JOB, other['id'], other)
            fence_deleted_meeting(db, 'M', self.owner['project_id'])
            self.assertEqual(self.store._get(db, JOB, other['id']), other)
            self.assertIsNone(db.execute("SELECT 1 FROM records WHERE kind=? AND id=?",
                                         (RECEIPT, other['id'])).fetchone())

    def test_deleted_receipt_matches_only_its_handoff_never_queues_or_recreates(self):
        self.configure()
        self.publish()
        job = self.sync._claim()
        self.assertTrue(self.sync._checked_payload(job))  # committed reservation, no external write
        with self.store.transaction() as db:
            fence_deleted_meeting(db, 'M', self.owner['project_id'])
            detached = self.store._get(db, RECEIPT, job['id'])
            self.assertEqual(detached['document'], 'unknown')
            self.assertEqual(detached['message'], 'stopped')
            self.assertEqual(set(detached), {'id', 'project_id', 'deleted_at', 'expires_at', 'document', 'message', 'lease'})
            returned = dict(state='queued', receipt_hash='validated', url='not-retained', remote_id='not-retained')
            finish_detached(db, {**job, 'lease':'unrelated'}, returned)
            self.assertEqual(self.store._get(db, RECEIPT, job['id']), detached)
            finish_detached(db, job, returned)
            stored = self.store._get(db, RECEIPT, job['id'])
            self.assertEqual(set(stored), set(detached) - {'lease'})
            self.assertEqual((stored['document'], stored['message']), ('received','stopped'))
        self.assertFalse(self.sync.process_one())
        self.assertEqual(self.sync.recent(self.owner), [])
        self.cli.create_document.assert_not_called()
        self.cli.send_message.assert_not_called()
        manage_receipt(self.store, self.owner, job['id'], clear=True)
        with self.store.transaction() as db:
            finish_detached(db, job, returned)
        self.assertEqual(list_receipts(self.store, self.owner), [])

    def test_unknown_message_and_abandoned_legacy_receipts_remain_distinguishable(self):
        self.configure()
        self.publish()
        self.sync.process_one()
        self.cli.send_message.side_effect = FeishuError('合成：没有回执', 'timeout', True)
        self.sync.process_one()
        self.assertFalse(self.sync.process_one())
        jid = self.latest()['id']
        with self.store.transaction() as db:
            legacy = dict(id='synthetic-legacy', meeting_id='M', project_id=self.owner['project_id'],
                          stage='document', state='sent', url='https://example.org/unverified')
            self.store._put(db, JOB, legacy['id'], legacy)
            fence_deleted_meeting(db, 'M', self.owner['project_id'])
        manage_receipt(self.store, self.owner, jid, clear=False)
        receipts = {row['id']: row for row in list_receipts(self.store, self.owner)}
        self.assertEqual((receipts[jid]['document'], receipts[jid]['message']), ('received', 'unknown'))
        self.assertIn('closed_at', receipts[jid])
        self.assertEqual(receipts['synthetic-legacy']['document'], 'unknown')
        other_owner = dict(self.owner, id='other-local-owner', project_id='other-project')
        with self.store.transaction() as db:
            self.store._put(db, 'member', other_owner['id'], other_owner)
        self.assertEqual(list_receipts(self.store, other_owner), [])
        with self.assertRaises(LiveError):
            manage_receipt(self.store, other_owner, jid, clear=True)
        self.assertFalse(self.sync.process_one())
        self.cli.send_message.assert_called_once()

    def test_older_document_approval_is_preserved_before_same_result_reconfirmation(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.sync.process_one()
        self.cli.send_message.side_effect = FeishuError('合成拒绝', 'permission')
        self.sync.process_one()
        with self.store.transaction() as db:
            # Pre-history-schema job, still holding its verifiable original confirmation.
            db.execute("UPDATE records SET data=json_remove(data,'$.approvals') WHERE kind=? AND id=?", (JOB, jid))
        old = self.latest()
        self.rerun()
        self.confirm(jid)
        first, second = self.latest()['approvals']
        self.assertEqual((first['kind'], first['actor'], first['at'], first['confirmation']),
                         ('manual', old['confirmed_by'], old['confirmed_at'], old['confirmation']))
        self.assertEqual(second['stage'], 'message')
        with self.store.transaction() as db:
            # On legacy notification-only data the missing first identity cannot be inferred.
            db.execute("UPDATE records SET data=json_remove(data,'$.approvals') WHERE kind=? AND id=?", (JOB, jid))
        display = self.sync.recent(self.owner, for_display=True)[0]['approvals']
        self.assertEqual(display[0], {'kind':'unrecorded', 'stage':'document'})
        self.assertEqual(display[1]['stage'], 'message')

    def test_pre_handoff_deletion_and_receipt_expiry(self):
        self.configure()
        self.publish()
        job = self.sync._claim()
        with self.store.transaction() as db:
            fence_deleted_meeting(db, 'M', self.owner['project_id'])
        self.assertIsNone(self.sync._checked_payload(job))
        receipt, = list_receipts(self.store, self.owner)
        self.assertEqual((receipt['document'], receipt['message']), ('stopped', 'stopped'))
        self.cli.create_document.assert_not_called()
        with self.assertRaises(LiveError):
            list_receipts(self.store, self.member)
        self.change(RECEIPT, job['id'], expires_at=time.time()-1)
        self.assertEqual(list_receipts(self.store, self.owner), [])
        self.sync = FeishuSync(self.store, self.cli)
        with self.store.read_transaction() as db:
            self.assertFalse(db.execute('SELECT 1 FROM records WHERE kind=?', (RECEIPT,)).fetchone())

    def test_legacy_and_promoted_cards_do_not_gain_auto_permission_through_research(self):
        self.configure()
        for i, marker in enumerate((None, 'inferred', 'unknown')):
            self.question.update(id='Q' + str(i), request_kind='explicit', origin='coordinator',
                                 manual_requested=True, priority=1)
            self.doc.update(question_id=self.question['id'])
            if marker:
                self.question['initial_request_kind'] = marker
            else:
                self.question.pop('initial_request_kind')
            self.publish()
            self.assertEqual(self.latest()['state'], 'awaiting')
            with self.assertRaises(LiveError):
                self.sync.retry(self.owner, self.latest()['id'], confirm_unknown=True)
        self.assertFalse(self.sync.process_one())
        self.cli.create_document.assert_not_called()
        self.cli.send_message.assert_not_called()

    def test_old_queue_and_indeterminate_receipts_cannot_gain_permission_from_retry(self):
        self.configure()
        self.publish()
        jid = self.latest()['id']
        with self.store.transaction() as db:
            db.execute("UPDATE records SET data=json_remove(data,'$.mode','$.target_hash') WHERE kind=?", (JOB,))
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        for state in ('failed', 'unknown'):
            self.change(JOB, jid, state=state)
            with self.assertRaises(LiveError):
                self.sync.retry(self.owner, jid, confirm_unknown=True)
        self.configure(False)
        self.assertEqual(self.latest()['state'], 'unknown')
        self.cli.create_document.assert_not_called()

    def test_awaiting_dismissal_cannot_be_revived_by_repeat_save_or_ordinary_retry(self):
        jid = self.pending_card()
        self.sync.review(self.owner, jid, dismiss=True)
        self.publish()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.assertFalse(self.sync.process_one())
        with self.assertRaises(LiveError):
            self.sync.retry(self.owner, jid)
        self.rerun()
        self.assertEqual(self.latest()['state'], 'awaiting')
        self.assertNotEqual(self.latest()['id'], jid)

    def test_confirmation_only_applies_to_the_reviewed_snapshot(self):
        jid = self.pending_card()
        first = self.sync.review(self.owner, jid)
        second = self.sync.review(self.owner, jid)
        self.assertNotEqual(first['fingerprint'], second['fingerprint'])
        with self.assertRaises(LiveError):
            self.sync.review(self.owner, jid, confirmation=first['fingerprint'])
        self.change('wb_meeting', 'M', title='更名后的合成会议')
        with self.assertRaises(LiveError):
            self.sync.review(self.owner, jid, confirmation=second['fingerprint'])
        self.confirm(jid)
        self.rerun()
        self.assertEqual(self.latest()['state'], 'awaiting')
        self.sync.process_one()
        self.cli.create_document.assert_not_called()
        self.cli.send_message.assert_not_called()

    def test_auth_preflight_document_change_prevents_creation(self):
        jid = self.pending_card()
        self.confirm(jid)
        def change_body(**kwargs):
            self.change('wb_document', 'D', content='校对后的新内容')
            return self.cli.status.return_value
        self.cli.status.side_effect = change_body
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.create_document.assert_not_called()

    def test_normal_end_between_creation_and_notification_preserves_exact_confirmation(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.sync.process_one()
        self.change('wb_meeting', 'M', state='ended', generation=2)
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'sent')
        self.cli.create_document.assert_called_once()
        self.cli.send_message.assert_called_once()

    def test_ordinary_meeting_end_allows_review_but_permission_change_does_not(self):
        jid = self.pending_card()
        self.change('wb_meeting', 'M', state='ended', generation=2)
        self.confirm(jid)
        self.change('wb_meeting', 'M', permissions={'updated_at': 124})
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.create_document.assert_not_called()

    def test_revoke_owner_after_document_preserves_receipt_but_stops_group(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.sync.process_one()
        self.change('member', self.owner['id'], enabled=False)
        self.sync.process_one()
        with self.store.read_transaction() as db:
            record = self.store._get(db, JOB, jid)
            self.assertEqual(record['state'], 'cancelled')
            self.assertEqual(record['url'], self.cli.create_document.return_value['url'])
        self.cli.send_message.assert_not_called()

    def test_retarget_after_preview_cannot_send_to_either_folder(self):
        jid = self.pending_card()
        preview = self.sync.review(self.owner, jid)
        self.configure(folder='new')
        with self.assertRaises(LiveError):
            self.sync.review(self.owner, jid, confirmation=preview['fingerprint'])
        self.assertFalse(self.sync.process_one())
        self.cli.create_document.assert_not_called()

    def test_approved_result_unknown_still_requires_separate_receipt_check(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.cli.create_document.side_effect = FeishuError('需核对', 'timeout', True)
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'unknown')
        with self.assertRaises(LiveError):
            self.sync.retry(self.owner, jid)
        self.change('wb_question', 'Q', generation=2)
        with self.assertRaises(LiveError):
            self.sync.retry(self.owner, jid, confirm_unknown=True)
        self.assertFalse(self.sync.process_one())
        self.cli.create_document.assert_called_once()

    def test_settings_without_saved_owner_stop_delivery_and_no_backfill(self):
        self.configure()
        self.change('wb_feishu_settings', self.owner['project_id'], authorized_by=None)
        self.publish()
        self.assertEqual(self.sync.recent(self.owner), [])
        self.configure()
        self.assertFalse(self.sync.process_one())

    def test_approval_does_not_follow_same_signature_across_changed_target_or_rename(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.change('wb_meeting', 'M', title='不能复用之前确认')
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.create_document.assert_not_called()

    def test_pending_list_independent_of_recent_limit(self):
        jid = self.pending_card()
        for _ in range(51):
            self.sync.enqueue_test(self.owner)
        self.assertNotIn(jid, [job['id'] for job in self.sync.recent(self.owner)])
        self.assertEqual([item['id'] for item in self.sync.pending(self.owner, 0)['items']], [jid])

    def test_disabled_history_and_local_conflicts_never_send(self):
        self.publish()
        self.configure()
        self.assertFalse(self.sync.process_one())
        self.doc['state'] = 'conflict'
        self.publish()
        self.assertFalse(self.sync.process_one())
        self.cli.create_document.assert_not_called()

    def test_saved_result_only_once_after_restart_notification_retry_uses_receipt(self):
        self.configure(); self.publish(); self.publish()
        self.assertEqual(len(self.sync.recent(self.owner)), 1)
        self.sync.process_one()
        first = self.latest()
        self.assertEqual(first['stage'], 'message')
        self.assertEqual(first['state'], 'queued')
        self.sync = FeishuSync(self.store, self.cli)
        self.cli.send_message.side_effect = FeishuError('飞书群未授权', 'permission')
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'failed')
        self.assertIn('未授权', self.latest()['error'])
        self.sync.retry(self.owner, first['id'])
        self.cli.send_message.side_effect = None
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'sent')
        self.assertIn('依据不足', self.cli.send_message.call_args.args[1])
        self.assertEqual(self.cli.send_message.call_args_list[0], self.cli.send_message.call_args_list[1])
        self.assertEqual(self.cli.create_document.call_count, 1)
        self.assertFalse(self.sync.process_one())

    def test_same_result_after_failed_notification_requires_review_only_for_message(self):
        self.configure()
        self.publish()
        self.sync.process_one()
        self.cli.send_message.side_effect = FeishuError('测试失败', 'permission')
        self.sync.process_one()
        failed = self.latest()
        self.rerun()
        self.assertEqual(self.latest()['state'], 'awaiting')
        self.assertFalse(self.sync.process_one())
        original = failed['approvals'][0]
        self.assertEqual((original['kind'], original['stage']), ('auto', 'document'))
        preview = self.confirm(failed['id'])
        self.assertEqual(self.latest()['approvals'][0], original)
        self.assertEqual(self.latest()['approvals'][1]['kind'], 'manual')
        self.assertIn(failed['url'], preview['message'])
        self.assertIn('仅补发', preview['body'])
        self.cli.send_message.side_effect = None
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'sent')
        self.cli.create_document.assert_called_once()
        self.assertEqual(self.cli.send_message.call_args_list[0], self.cli.send_message.call_args_list[1])

    def test_restricted_meeting_title_never_enters_delivery(self):
        self.configure()
        for title in ('内部保密', '禁止外发', '预算500万元'):
            self.meeting['title'] = title
            self.publish()
            self.assertEqual(self.sync.recent(self.owner), [])

    def test_reconfirmed_notification_cannot_use_replaced_link(self):
        self.configure()
        self.publish()
        self.sync.process_one()
        self.cli.send_message.side_effect = FeishuError('测试失败', 'permission')
        self.sync.process_one()
        self.rerun()
        jid = self.latest()['id']
        self.confirm(jid)
        self.change(JOB, jid, remote_id='OtherDoc', url='https://example.feishu.cn/docx/OtherDoc')
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.send_message.assert_called_once()

    def test_new_destination_never_redirects_already_saved_document(self):
        self.configure(); self.publish(); self.sync.process_one(); self.configure(folder='different')
        self.assertFalse(self.sync.process_one())
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.send_message.assert_not_called()
        self.configure(False)
        with self.assertRaises(LiveError):
            self.sync.enqueue_test(self.owner)

    def rerun(self):
        self.question['generation'] += 1
        self.doc['question_generation'] = self.question['generation']
        self.doc['content'] += '\n新一轮保存'
        self.doc['hash'] = digest(self.doc['content'])
        self.publish()

    def test_repeated_answer_and_sources_ignore_new_retrieval_time(self):
        self.configure()
        source = {'id':'source-1', 'url':'https://example.org', 'retrieved_at':'first'}
        self.question['result']['sources'] = [source]
        self.publish(); self.sync.process_one(); self.sync.process_one()
        receipt = self.latest()
        source['retrieved_at'] = 'second'
        self.rerun()
        self.assertFalse(self.sync.process_one())
        self.assertEqual(self.latest()['message_id'], receipt['message_id'])
        self.assertEqual(self.latest()['id'], receipt['id'])
        self.assertEqual(self.cli.create_document.call_count, 1)
        self.assertEqual(self.cli.send_message.call_count, 1)

    def test_changed_source_creates_revision_linked_only_within_same_destination(self):
        self.configure(); self.publish(); self.sync.process_one(); self.sync.process_one()
        first = self.latest()
        self.question['result']['sources'] = [{'title':'新增来源', 'url':'https://example.org/source'}]
        self.rerun(); self.sync.process_one(); self.sync.process_one()
        _, title, content = self.cli.create_document.call_args.args
        self.assertIn('修订版', title)
        self.assertIn(first['url'], content)
        self.assertIn('修订版', self.cli.send_message.call_args.args[1])
        self.configure(folder='new-destination'); self.rerun(); self.sync.process_one()
        dest, title, content = self.cli.create_document.call_args.args
        self.assertEqual(dest, 'new-destination')
        self.assertNotIn(first['url'], content)
        self.assertNotIn('修订版', title)

    def test_same_answer_during_auth_preflight_cannot_retarget_inflight_delivery(self):
        self.configure(); self.publish()
        def rerun_while_authenticating(**kwargs):
            self.rerun()
            return dict(connected=True, account_key='fixture')
        self.cli.status.side_effect = rerun_while_authenticating
        self.sync.process_one()
        self.cli.status.side_effect = None
        self.assertFalse(self.sync.process_one())
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.assertEqual(self.latest()['generation'], 1)
        self.cli.create_document.assert_not_called()
        self.cli.send_message.assert_not_called()

    def test_revised_and_deleted_documents_do_not_leave_machine(self):
        self.configure(); self.publish()
        with self.store.transaction() as db:
            self.question.update(generation=2)
            self.store._put(db, 'wb_question', 'Q', self.question)
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.doc['question_generation'] = 2
        self.publish()
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_meeting' AND id='M'")
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.create_document.assert_not_called()

    def test_ambiguous_document_outcome_never_automatically_creates_duplicate(self):
        self.configure(chat=''); self.publish()
        self.cli.create_document.side_effect = FeishuError('可能已生成', 'timeout', True)
        self.sync.process_one()
        self.assertFalse(self.sync.process_one())
        self.assertEqual(self.latest()['state'], 'unknown')
        with self.assertRaises(LiveError):
            self.sync.retry(self.owner, self.latest()['id'])
        self.sync.retry(self.owner, self.latest()['id'], confirm_unknown=True)
        self.cli.create_document.side_effect = None
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'sent')
        self.cli.send_message.assert_not_called()

    def test_real_delivery_rechecks_restriction_added_after_queueing(self):
        self.configure()
        self.meeting['data_scope'] = 'real'
        self.question.update(detection_context='meeting', answer_context='no_memory',
                             evidence_need='public', state='completed', public_query='公开技术文档',
                             source_refs=[{'segment_id': 'basis', 'revision': 1}])
        self.question['result'].update(evidence_status='supported', claims=[{'text': '合成公开资料'}])
        with self.store.transaction() as db:
            self.store._put(db, 'wb_segment', 'M:basis', dict(id='basis', meeting_id='M', type='transcript.final',
                            revision=1, event_seq=2, text='请核对这项技术的公开文档。'))
        self.publish()
        self.assertEqual(self.latest()['state'], 'queued')
        with self.store.transaction() as db:
            self.store._put(db, 'wb_segment', 'M:limit', dict(id='limit', meeting_id='M', type='transcript.final',
                            revision=1, event_seq=3, text='这个事项不要对外传播。'))
        self.assertTrue(self.sync.process_one())
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.create_document.assert_not_called()

    def test_real_legacy_or_memory_assisted_cards_are_never_treated_as_public(self):
        self.configure()
        self.meeting['data_scope'] = 'real'
        self.question.update(evidence_need='public', state='completed', public_query='合成公开词')
        self.question['result'].update(evidence_status='supported', claims=[{'text': '合成公开资料'}])
        with self.store.read_transaction() as db:
            for detection, answer, allowed in ((None, None, False), (None, 'no_memory', False),
                    ('meeting', None, False), ('memory', 'no_memory', False),
                    ('meeting', 'memory', False), ('meeting', 'no_memory', True)):
                with self.subTest(detection=detection, answer=answer):
                    q = {**self.question, 'detection_context': detection, 'answer_context': answer}
                    self.assertEqual(self.sync._shareable(db, self.meeting, q), allowed)
        self.publish()
        self.assertFalse(self.sync.recent(self.owner))
        self.assertFalse(self.sync.process_one())
        self.cli.create_document.assert_not_called()

    def test_notification_rechecks_provenance_without_erasing_observed_creation(self):
        self.configure()
        self.meeting['data_scope'] = 'real'
        self.question.update(detection_context='meeting', answer_context='no_memory',
                             evidence_need='public', state='completed', public_query='合成公开词')
        self.question['result'].update(evidence_status='supported', claims=[{'text': '合成公开资料'}])
        self.publish()
        self.assertTrue(self.sync.process_one())
        self.assertEqual(self.latest()['stage'], 'message')
        self.change('wb_question', self.question['id'], detection_context='memory')
        self.assertTrue(self.sync.process_one())
        job = self.latest()
        self.assertEqual((job['state'], job['remote_id']), ('cancelled', 'synthetic'))
        self.cli.create_document.assert_called_once()
        self.cli.send_message.assert_not_called()

    def test_crash_after_sending_without_receipt_is_unknown(self):
        self.configure(); job = self.sync.enqueue_test(self.owner)
        self.sync._claim()
        with self.store.transaction() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.updated_at',?) WHERE kind=? AND id=?", (time.time()-700, JOB, job['id']))
        self.sync = FeishuSync(self.store, self.cli)
        self.assertTrue(self.sync.process_one())
        self.assertEqual(self.latest()['state'], 'unknown')
        self.cli.create_document.assert_not_called()

    def test_evidence_or_authority_drift_blocks_each_remaining_write(self):
        # Independent jobs: no confirmation, one approval awaiting dispatch, then
        # a document already created. Never count a prior document as a notification.
        for phase in ('preview', 'document', 'message'):
            for field in ('title', 'query', 'sources', 'ref', 'revision', 'dispute', 'text',
                          'body', 'permission', 'target', 'scope', 'review_rule'):
                with self.subTest(phase=phase, field=field):
                    qid = f'{phase}-{field}'
                    self.cli.reset_mock()
                    self.question.update(id=qid, source_refs=[{'segment_id': 's', 'revision': 1}])
                    self.doc.update(question_id=qid)
                    with self.store.transaction() as db:
                        self.store._put(db, 'wb_segment', 'M:s', dict(id='s', meeting_id='M',
                            type='transcript.final', revision=1, event_seq=1, text='合成提问'))
                    jid = self.pending_card()
                    preview = self.sync.review(self.owner, jid)
                    if phase != 'preview':
                        self.sync.review(self.owner, jid, confirmation=preview['fingerprint'])
                    if phase == 'message':
                        self.assertTrue(self.sync.process_one())
                        self.assertEqual(self.latest()['stage'], 'message')
                    changes = {
                        'title': ('wb_question', qid, dict(title='修订')),
                        'query': ('wb_question', qid, dict(public_query='另一个范围')),
                        'sources': ('wb_question', qid, dict(result={**self.question['result'],
                                                                     'sources': [{'id': 'new'}]})),
                        'ref': ('wb_question', qid, dict(source_refs=[])),
                        'revision': ('wb_segment', 'M:s', dict(revision=2)),
                        'dispute': ('wb_segment', 'M:s', dict(transcript_disputed=True)),
                        'text': ('wb_segment', 'M:s', dict(text='校对后的依据')),
                        'body': ('wb_document', 'D', dict(content='更新正文', hash=digest('更新正文'))),
                        'permission': ('wb_meeting', 'M', dict(permissions={'updated_at': 456})),
                        'scope': ('wb_meeting', 'M', dict(data_scope='real')),
                        'target': ('wb_feishu_settings', self.owner['project_id'], dict(chat_id='oc_new')),
                        'review_rule': ('wb_question', qid, dict(feishu_review_required=True)),
                    }
                    kind, key, delta = changes[field]
                    self.change(kind, key, **delta)
                    if phase == 'preview':
                        with self.assertRaises(LiveError):
                            self.sync.review(self.owner, jid, confirmation=preview['fingerprint'])
                        self.sync.review(self.owner, jid, dismiss=True)
                    else:
                        self.assertTrue(self.sync.process_one())
                    self.assertEqual(self.latest()['state'], 'cancelled')
                    self.assertFalse(self.sync.process_one())
                    self.assertEqual(self.cli.create_document.call_count, int(phase == 'message'))
                    self.cli.send_message.assert_not_called()

    def test_target_mismatch_or_revocation_during_preflight_stops_dispatch(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.cli.validate_folder.side_effect = lambda token: dict(token='another', name='测试文件夹')
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.create_document.assert_not_called()
        self.cli.validate_folder.side_effect = lambda token: dict(token=token, name='测试文件夹')
        self.rerun()
        self.confirm(self.latest()['id'])
        self.sync.process_one()
        self.assertEqual(self.latest()['stage'], 'message')
        def revoke(chat_id):
            self.change('member', self.owner['id'], enabled=False)
            return dict(id=chat_id, name='测试群')
        self.cli.validate_chat.side_effect = revoke
        self.sync.process_one()
        self.cli.create_document.assert_called_once()
        self.cli.send_message.assert_not_called()

    def test_confirmation_does_not_follow_a_replaced_creation_receipt(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.sync.process_one()
        self.change(JOB, jid, remote_id='OtherDoc', url='https://example.feishu.cn/docx/OtherDoc')
        self.sync = FeishuSync(self.store, self.cli)
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.cli.send_message.assert_not_called()

    def test_unverifiable_document_is_never_reported_as_sent_or_notified(self):
        self.configure()
        self.publish()
        self.cli.create_document.return_value['document_id'] = 'Different'
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'unknown')
        self.assertFalse(self.sync.process_one())
        self.cli.send_message.assert_not_called()

    def test_unknown_notification_preserves_document_without_auto_retry(self):
        jid = self.pending_card()
        self.confirm(jid)
        self.sync.process_one()
        self.cli.send_message.return_value = {}
        self.sync.process_one()
        self.sync = FeishuSync(self.store, self.cli)
        self.assertFalse(self.sync.process_one())
        job = self.latest()
        self.assertEqual((job['state'], job['stage']), ('unknown', 'message'))
        self.assertEqual(job['url'], self.cli.create_document.return_value['url'])
        with self.assertRaises(LiveError):
            self.sync.retry(self.owner, jid)
        self.cli.create_document.assert_called_once()
        self.cli.send_message.assert_called_once()

    def test_old_authorization_does_not_replay_when_target_changes(self):
        self.configure()
        self.publish()
        self.change(JOB, self.latest()['id'], delivery_version=1)
        self.sync = FeishuSync(self.store, self.cli)
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.configure(folder='new')
        self.publish()
        self.assertFalse(self.sync.process_one())
        self.cli.create_document.assert_not_called()
        self.cli.send_message.assert_not_called()

    def test_detected_explicit_card_needs_original_version_and_valid_basis_for_auto(self):
        self.configure()
        self.question.update(origin='coordinator')
        self.publish()
        self.assertEqual(self.latest()['state'], 'awaiting')
        with self.store.transaction() as db:
            self.store._put(db, 'wb_segment', 'M:s', dict(id='s', meeting_id='M',
                type='transcript.final', revision=1, event_seq=1, text='请帮我查证合成问题'))
        self.question.update(source_refs=[{'segment_id': 's', 'revision': 1}], version=2)
        self.doc.update(question_version=2)
        self.rerun()
        self.assertEqual(self.latest()['state'], 'awaiting')
        self.assertFalse(self.sync.process_one())
        self.question.update(id='explicit', version=1)
        self.doc.update(question_id='explicit', question_version=1)
        self.publish()
        self.assertEqual(self.latest()['state'], 'queued')
        self.sync.process_one()
        self.cli.validate_chat.side_effect = lambda cid: dict(id='oc_other', name='测试群')
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.assertEqual(self.latest()['url'], self.cli.create_document.return_value['url'])
        self.cli.create_document.assert_called_once()
        self.cli.send_message.assert_not_called()

    def test_unrelated_minutes_do_not_invalidate_a_doc_only_approval(self):
        self.configure(chat='')
        self.question.update(origin='coordinator', initial_request_kind='inferred')
        self.publish()
        preview = self.confirm(self.latest()['id'])
        self.assertEqual(preview['message'], '')
        self.change('wb_meeting', 'M', summary={'revision': 22})
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'sent')
        self.cli.create_document.assert_called_once_with(preview['folder_token'], preview['title'], preview['body'])
        self.cli.send_message.assert_not_called()

    def test_identity_change_and_member_actions_fail_closed(self):
        self.configure(); self.publish()
        for action in (lambda:self.sync.settings(self.member), lambda:self.sync.recent(self.member), lambda:self.sync.enqueue_test(self.member)):
            with self.assertRaises(LiveError):
                action()
        self.cli.status.return_value.update(account_key='different')
        self.sync.process_one()
        self.assertEqual(self.latest()['state'], 'failed')
        self.cli.create_document.assert_not_called()

    def test_slow_creation_does_not_hold_meeting_write_lock_or_duplicate(self):
        self.configure(); self.publish()
        entered, release = threading.Event(), threading.Event()
        receipt = self.cli.create_document.return_value
        def slow(*_):
            entered.set()
            release.wait(5)
            return receipt
        self.cli.create_document.side_effect = slow
        runner = threading.Thread(target=self.sync.process_one)
        runner.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(self.sync.process_one())
            # The settings transaction can commit even while the remote write is blocked.
            self.configure(False)
        finally:
            release.set(); runner.join(5)
        self.assertEqual(self.latest()['state'], 'cancelled')
        self.assertTrue(self.latest()['url'])
        self.cli.send_message.assert_not_called()

    def test_b1_local_only_and_restricted_segments_block_enqueue_and_cancel_in_flight_jobs(self):
        self.configure()
        # 1) Orthogonal matrix: active local_only, restricted_segment_ids, resumed without approval, and DB segment flag
        cases = [
            ("active_local_only", {"local_only": {"active": True}}, None),
            ("unapproved_restricted_ids", {"local_only": {"active": False, "restricted_segment_ids": ["s-priv"]}}, None),
            ("resumed_unapproved", {"local_only": {"active": False, "has_resumed_from_local_only": True}}, None),
            ("db_restricted_segment_row", {}, {"id": "s-priv", "meeting_id": "M", "type": "transcript.final",
                                               "text": "仅本机受限片段", "local_only_restricted": True}),
        ]
        for label, meeting_patch, seg_row in cases:
            with self.subTest(case=label):
                with self.store.transaction() as db:
                    db.execute("DELETE FROM records WHERE kind='wb_feishu_job'")
                    db.execute("DELETE FROM records WHERE kind='wb_segment'")
                    m_doc = {**self.meeting, **meeting_patch}
                    self.store._put(db, "wb_meeting", m_doc["id"], m_doc)
                    self.store._put(db, "wb_question", self.question["id"], self.question)
                    self.store._put(db, "wb_document", self.doc["id"], self.doc)
                    if seg_row is not None:
                        self.store._put(db, "wb_segment", f"M:{seg_row['id']}", seg_row)
                    self.sync.enqueue_saved(db, m_doc, self.question, self.doc)
                self.assertEqual(self.sync.recent(self.owner), [])

        # 2) In-flight auto job queued BEFORE local_only is activated must be cancelled at claim/dispatch time
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_segment'")
        self.publish()
        self.assertEqual(self.latest()["state"], "queued")
        self.change("wb_meeting", "M", local_only={"active": True})
        self.assertTrue(self.sync.process_one())
        self.assertEqual(self.latest()["state"], "cancelled")
        self.cli.create_document.assert_not_called()
        self.cli.send_message.assert_not_called()

        # 3) Awaiting manual review job also fails closed (409) once a local_only_restricted segment exists
        with self.store.transaction() as db:
            db.execute("DELETE FROM records WHERE kind='wb_feishu_job'")
            self.store._put(db, "wb_meeting", self.meeting["id"], self.meeting)
        jid = self.pending_card()
        with self.store.transaction() as db:
            self.store._put(db, "wb_segment", "M:s-late-priv", {
                "id": "s-late-priv", "meeting_id": "M", "type": "transcript.final",
                "text": "会中切仅本机段落", "local_only_restricted": True,
            })
        with self.assertRaises(LiveError) as ctx:
            self.sync.review(self.owner, jid)
        self.assertEqual(ctx.exception.status, 409)


if __name__ == '__main__':
    unittest.main()
