"""Owner-facing Feishu settings and the local delivery thread."""

import logging
import threading

from flask import Blueprint, g, jsonify, request

from live.feishu_cli import FeishuCLI
from live.feishu_receipts import list_receipts, manage_receipt
from live.feishu_sync import FeishuSync
from live.store import require


class FeishuWorker:
    def __init__(self, sync, *, poll_interval=2.0):
        self.sync = sync
        self.poll_interval = poll_interval
        self.stopped = threading.Event()
        self._wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name="feishu-delivery", daemon=True)

    def notify(self):
        self._wake.set()

    def _run(self):
        while not self.stopped.is_set():
            self._wake.clear()
            if self.stopped.is_set():
                break
            try:
                if self.sync.process_one():
                    continue
            except Exception as exc:
                # Subprocess details may contain private identifiers or text.
                logging.getLogger(__name__).warning("Feishu delivery loop: %s", type(exc).__name__)
            self._wake.wait(self.poll_interval)

    def start(self):
        self.thread.start()

    def close(self):
        self.stopped.set()
        self._wake.set()
        self.thread.join(timeout=2)


def register_feishu(app, wb):
    cli = app.config.get('WORKBENCH_FEISHU_CLIENT') or FeishuCLI()
    sync = FeishuSync(wb.store, cli)
    wb.feishu_sync = sync
    worker = FeishuWorker(sync)
    sync.on_work_available = worker.notify
    app.extensions['feishu_worker'] = worker

    api = Blueprint('feishu', __name__, url_prefix='/live/v2/feishu')

    @api.before_request
    def owner_only():
        require(g.member['role'] == 'owner', '仅工作区主持人可使用飞书同步设置', 403)

    def fields(*allowed, required=()):
        value = request.get_json(silent=True)
        require(isinstance(value, dict) and not (value.keys() - set(allowed)) and set(required) <= value.keys(),
                '飞书设置参数无效，请刷新后重试', 400)
        return value

    def guard_job_outbound_fence(job_id):
        import json as _json

        with sync.store.read_transaction() as db:
            row = db.execute("SELECT data FROM records WHERE kind='wb_feishu_job' AND id=?", (job_id,)).fetchone()
            if not row:
                return
            job = _json.loads(row[0])
            mid = job.get('meeting_id')
            if not mid:
                return
            mrow = db.execute("SELECT data FROM records WHERE kind='wb_meeting' AND id=?", (mid,)).fetchone()
            if not mrow:
                return
            meeting = _json.loads(mrow[0])
            if meeting.get('project_id') != g.member.get('project_id'):
                return
            require(
                not wb._is_meeting_local_only_active(meeting),
                '本场处于仅本机或停发状态，禁止飞书外发',
                409,
            )
            require(
                not wb._has_unapproved_local_only_segments(meeting) and not meeting.get("private_draft"),
                '本场包含仅本机期间的受限片段，未另行明确授权前禁止飞书外发',
                409,
            )

    def snapshot():
        with sync.store.read_transaction() as db:
            settings = sync.public_settings(db, g.member)
            recent = sync.recent(g.member, for_display=True, db=db)
            pending = sync.pending(g.member, 0, db=db)
            receipts = list_receipts(sync.store, g.member, db=db)
        labels = {'awaiting': '待确认', 'queued': '等待同步', 'running': '正在同步', 'sent': '已同步', 'failed': '同步失败',
                  'unknown': '结果待核对', 'cancelled': '已取消'}
        notification = {'queued': '通知待发', 'running': '通知发送中', 'failed': '通知失败',
                        'unknown': '通知待核对', 'cancelled': '通知已停止'}
        jobs = []
        for item in recent:
            public = {k: item.get(k) for k in ('id', 'title', 'state', 'stage', 'error', 'url')}
            public['state_label'] = labels.get(item['state'], item['state'])
            if item.get('stage') == 'message' and item.get('url') and item['state'] in notification:
                public['state_label'] = '文档已建 · ' + notification[item['state']]
            public['retryable'] = item.get('retryable', False)
            public['approvals'] = [{key: event.get(key) for key in ('kind', 'stage', 'at', 'actor')}
                                   for event in item.get('approvals', [])]
            jobs.append(public)
        return jsonify(settings=settings, jobs=jobs, pending=pending, deleted_receipts=receipts)

    @api.get('/settings')
    def get_settings():
        return snapshot()

    @api.put('/settings')
    def put_settings():
        value = fields('revision', 'enabled', 'folder', 'chat_id', 'chat_name', required=('revision', 'enabled'))
        value.pop('chat_name', None)  # resolve the authoritative name in the CLI adapter
        sync.save(g.member, value)
        if isinstance(cli, FeishuCLI) and not value.get('enabled'):
            cli.invalidate_status_cache()
        return snapshot()

    @api.get('/status')
    def get_status():
        refresh = (request.args.get('refresh') or '').strip().lower() in {'1', 'true', 'yes'}
        status = cli.status(use_cache=not refresh) if isinstance(cli, FeishuCLI) else cli.status()
        return jsonify(installed=status['available'], authorized=status['connected'], user_name=status['account_name'],
                       configured=status['configured'], message=status['message'], version=status['version'])

    @api.post('/auth/start')
    def start_auth():
        fields()
        result = cli.auth_start()
        return jsonify(verification_url=result['verification_url'], expires_in=result.get('expires_in'))

    @api.post('/auth/poll')
    def poll_auth():
        fields()
        result = cli.auth_poll()
        return jsonify(state=result['state'], authorized=result['state'] in {'authorized','connected'}, message=result['message'])

    @api.post('/folder')
    def folder():
        value = fields('folder', required=('folder',))
        return jsonify(cli.validate_folder(value['folder']))

    @api.post('/chats')
    def chats():
        value = fields('query', required=('query',))
        return jsonify(items=cli.search_chats(value['query']))

    @api.get('/pending')
    def pending():
        cursor = request.args.get('cursor')
        if cursor is not None and cursor != '':
            require(len(cursor) <= 256, '页码无效', 400)
            return jsonify(sync.pending(g.member, 0, cursor=cursor))
        offset = request.args.get('offset', type=int) if 'offset' in request.args else 0
        require(offset is not None and 0 <= offset <= 2**31 - 1, '页码无效', 400)
        return jsonify(sync.pending(g.member, offset))

    @api.post('/jobs/<job_id>/preview')
    def preview(job_id):
        from live.minutes_service import strip_private_continuity

        fields()
        guard_job_outbound_fence(job_id)
        response = jsonify(strip_private_continuity(sync.review(g.member, job_id)))
        response.headers['Cache-Control'] = 'no-store'
        return response

    @api.post('/jobs/<job_id>/confirm')
    def confirm(job_id):
        data = fields('fingerprint', required=('fingerprint',))
        require(isinstance(data['fingerprint'], str) and len(data['fingerprint']) == 64, '请先核对待发送内容', 400)
        guard_job_outbound_fence(job_id)
        sync.review(g.member, job_id, confirmation=data['fingerprint'])
        return snapshot()

    @api.post('/jobs/<job_id>/dismiss')
    def dismiss(job_id):
        fields()
        sync.review(g.member, job_id, dismiss=True)
        return snapshot()

    @api.post('/jobs/<job_id>/retry')
    def retry(job_id):
        value = fields('confirm_unknown')
        guard_job_outbound_fence(job_id)
        sync.retry(g.member, job_id, confirm_unknown=value.get('confirm_unknown') is True)
        return snapshot()

    @api.post('/deleted-receipts/<jid>/close')
    def close_receipt(jid):
        fields()
        manage_receipt(sync.store, g.member, jid, clear=False)
        return snapshot()

    @api.post('/deleted-receipts/<jid>/clear')
    def clear_receipt(jid):
        fields()
        manage_receipt(sync.store, g.member, jid, clear=True)
        return snapshot()

    @api.post('/test')
    def test_delivery():
        fields()
        job = sync.enqueue_test(g.member)
        return jsonify(id=job['id'], message='合成测试已加入队列，请在最近同步中查看文档和通知结果。')

    app.register_blueprint(api)
