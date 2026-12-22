import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import uuid

import attachments
import collector
import native_chat as chat


QUEUE_METHODS = ('thread/queue/list', 'thread/queue/add', 'thread/queue/start', 'turn/steer')
PAGED_READS = ('thread/items/list', 'thread/turns/list')


def paged(thread, method, params):
    """app-server history pages, newest first: items with their turn id, or turns with no items."""
    turns = thread['turns']
    if method == 'thread/items/list':
        rows = [{'item': item, 'turnId': turn['id']} for turn in turns if isinstance(turn, dict) for item in turn.get('items') or []]
    else:
        def view(turn):
            # A malformed turn is passed on as it is, for the reader to reject.
            if not isinstance(turn, dict):
                return turn
            if params.get('itemsView') == 'summary':
                # As app-server's display summary: the question and the final answer.
                items = [item for item in turn.get('items') or [] if item.get('type') == 'userMessage']
                answers = [item for item in turn.get('items') or [] if item.get('type') == 'agentMessage']
                return {**turn, 'items': items + answers[-1:], 'itemsView': 'summary'}
            return {**turn, 'items': [], 'itemsView': 'notLoaded'}
        rows = [view(turn) for turn in turns]
    rows.reverse()
    start = int(params.get('cursor') or 0)
    end = start + params['limit']
    return {'data': rows[start:end], 'nextCursor': str(end) if end < len(rows) else None}


def snapshot(thread):
    """Outcomes answering every read from one fixed snapshot, whatever the client writes later."""
    return {'thread/read': lambda params: {'thread': thread if params.get('includeTurns') else {**thread, 'turns': []}},
            **{method: (lambda params, method=method: paged(thread, method, params)) for method in PAGED_READS}}


def methods(client):
    """Calls in order, a metadata read with its history pages counted as one thread/read."""
    return [method for method, _ in client.calls if method not in PAGED_READS]


class FakeClient:
    """app-server turn/start contract: idle starts a turn, a running turn absorbs the input.

    Any other write (queue, steer, approval answers) is unexpected and fails loudly.
    """
    def __init__(self, thread, outcomes=None):
        self.thread = thread
        self.outcomes = outcomes or {}
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def call(self, method, params):
        self.calls.append((method, params))
        if method in self.outcomes:
            value = self.outcomes[method]
            if isinstance(value, Exception):
                raise value
            if callable(value):
                return value(params)
            return value
        if method == 'thread/read':
            if params.get('includeTurns'):
                return {'thread': self.thread}
            return {'thread': {**self.thread, 'turns': []}}
        if method in PAGED_READS:
            return paged(self.thread, method, params)
        if method == 'turn/start':
            item = {'type': 'userMessage', 'id': 'item-' + str(len(self.calls)),
                    'clientId': params['clientUserMessageId'], 'content': params['input']}
            running = [turn for turn in self.thread['turns'] if turn.get('status') == 'inProgress']
            if running:
                running[-1].setdefault('items', []).append(item)
                return {'turn': running[-1]}
            turn = {'id': 'turn-' + str(len(self.thread['turns']) + 1), 'status': 'inProgress',
                    'items': [item], 'startedAt': 1}
            self.thread['turns'].append(turn)
            self.thread['status'] = {'type': 'active', 'activeFlags': []}
            return {'turn': turn}
        raise AssertionError(method)


class NativeChatTests(unittest.TestCase):
    def test_concurrent_observation_reuses_only_inflight_listing_for_this_home(self):
        import time
        from concurrent.futures import Future
        waiting = Future()
        waiting.set_result([{"id": "a"}])
        with patch.dict(chat._listings, {("claude", "/one"): waiting}), patch.object(
                chat.native, "_claude_run", return_value="[]") as run:
            deadline = time.monotonic() + 2
            self.assertEqual(chat._agent_listing("claude", "/one", deadline), [{"id": "a"}])
            run.assert_not_called()
            for _ in range(2):
                self.assertEqual(chat._agent_listing("claude", "/two", deadline), [])
            self.assertEqual(run.call_count, 2)

    def test_observation_does_not_download_tool_history(self):
        thread = {"id": "x", "status": {"type": "active"}, "turns": [
            {"id": "a", "status": "completed"}, {"id": "b", "status": "inProgress"}]}
        client = FakeClient(thread, snapshot(thread))
        result = chat._thread(client, {"id": "x"}, status_only=True)
        self.assertEqual(chat._state(result)["activeTurnId"], "b")
        self.assertEqual([m for m, _ in client.calls], ["thread/read", "thread/turns/list"])
        self.assertEqual(client.calls[-1][1]["itemsView"], "notLoaded")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.cwd = self.home / 'project'
        self.cwd.mkdir()
        self.source = {'agent': 'codex', 'home': '.codex-isolated',
                       'id': str(uuid.uuid4()), 'cwd': str(self.cwd)}
        self.request = 'board-test-' + uuid.uuid4().hex
        self.args = {'action': 'send', 'source': self.source, 'requestId': self.request,
                     'input': [{'type': 'text', 'text': 'fixture message'}]}

    def thread(self, kind='idle', direct=True):
        return {'id': self.source['id'], 'cwd': str(self.cwd), 'turns': [],
                'status': {'type': kind, 'activeFlags': []}, 'canAcceptDirectInput': direct,
                'source': 'cli', 'updatedAt': 1}

    def handle(self, client, args=None):
        with patch.object(chat, '_client', return_value=client) as connect:
            result = chat.handle(args or self.args, home=self.home)
        identity = connect.call_args.args[0]
        self.assertEqual(identity['home'], self.source['home'])
        self.assertEqual(identity['id'], self.source['id'])
        return result

    def writes(self, client):
        return [(method, params) for method, params in client.calls if method not in ('thread/read',) + PAGED_READS]

    def models(self):
        return {'data': [{'model': name, 'displayName': name, 'defaultReasoningEffort': 'low',
                          'supportedReasoningEfforts': [{'reasoningEffort': level} for level in levels]}
                         for name, levels in [('example-one', ['low', 'high']), ('example-two', ['low'])]],
                'nextCursor': None}

    def command(self, client, command, value=None, request='control-0001'):
        return self.handle(client, {'action': 'command', 'source': self.source, 'command': command,
                                    'value': value, 'requestId': request})

    def test_fork_clones_exact_completed_turn_once_and_defers_goal(self):
        thread = self.thread()
        thread['turns'] = [{'id': 'turn-one', 'status': 'completed', 'items': []}]
        child_id = str(uuid.uuid4())
        client = FakeClient(thread, {'thread/fork': {'thread': {'id': child_id, 'forkedFromId': thread['id'], 'cwd': thread['cwd']}}})
        result = self.command(client, 'fork', 'turn-one')
        self.assertEqual((result['status'], result['id']), ('created', child_id))
        self.assertEqual(self.command(client, 'fork', 'turn-one'), result)
        forks = [params for method, params in client.calls if method == 'thread/fork']
        self.assertEqual(forks, [{'threadId': thread['id'], 'lastTurnId': 'turn-one', 'deferGoalContinuation': True}])
        with self.assertRaises(ValueError): self.command(client, 'fork', None)

    def test_fork_never_repeats_uncertain_or_unverified_source(self):
        thread = self.thread()
        client = FakeClient(thread, {'thread/fork': TimeoutError('fixture')})
        self.assertEqual(self.command(client, 'fork')['status'], 'unknown')
        self.assertEqual(self.command(client, 'fork')['status'], 'unknown')
        self.assertEqual(methods(client).count('thread/fork'), 1)
        for change, value in [({'status': {'type': 'active', 'activeFlags': []}}, None),
                              ({'cwd': '/wrong'}, None), ({}, 'missing-turn')]:
            with self.subTest(change=change, value=value):
                other = FakeClient({**self.thread(), **change})
                self.assertEqual(self.command(other, 'fork', value, request='control-0002')['status'], 'rejected')
                self.assertNotIn('thread/fork', methods(other))

    def test_batch_send_rechecks_idle_before_native_input(self):
        initial = self.thread()
        active = self.running()
        client = FakeClient(initial)
        with patch.object(chat, '_thread', side_effect=[initial, active]):
            result = self.handle(client, {**self.args, 'requireIdle': True})
        self.assertEqual(result['delivery'], 'rejected')
        self.assertNotIn('turn/start', methods(client))

    def test_model_choices_are_account_catalog_and_changes_only_apply_on_an_idle_send(self):
        thread = {**self.thread(), 'model': 'example-one', 'reasoningEffort': 'high'}
        client = FakeClient(thread, {'model/list': self.models()})
        catalog = self.command(client, 'models')
        self.assertEqual([row['model'] for row in catalog['models']], ['example-one', 'example-two'])
        self.assertEqual(catalog['current'], {'model': 'example-one', 'effort': 'high'})
        chosen = self.command(client, 'model', 'example-two')
        self.assertEqual(chosen['next'], {'model': 'example-two', 'effort': 'low'})
        self.assertEqual(chosen['current']['model'], 'example-one')
        self.assertNotIn('turn/start', methods(client))
        result = self.handle(client)
        self.assertTrue(result['confirmed'])
        sent = next(params for method, params in client.calls if method == 'turn/start')
        self.assertEqual(set(sent), {'threadId', 'input', 'clientUserMessageId', 'model', 'effort'})
        self.assertEqual((sent['model'], sent['effort']), ('example-two', 'low'))

    def test_invalid_model_effort_and_busy_commands_never_submit_a_native_operation(self):
        thread = {**self.thread(), 'model': 'example-one', 'reasoningEffort': 'high'}
        client = FakeClient(thread, {'model/list': self.models()})
        for command, value in [('model', '../../auth.json'), ('effort', 'ultra'), ('compact', 'extra')]:
            with self.assertRaises(ValueError): self.command(client, command, value)
        self.assertFalse(any(method in ('turn/start', 'thread/compact/start') for method in methods(client)))
        busy = FakeClient(self.running(), {'model/list': self.models()})
        with self.assertRaisesRegex(ValueError, '끝난'): self.command(busy, 'compact')
        self.assertEqual(self.writes(busy), [])

    def test_model_request_replay_does_not_overwrite_a_later_choice_and_preferences_survive_restart(self):
        client = FakeClient({**self.thread(), 'model': 'example-one', 'reasoningEffort': 'high'}, {'model/list': self.models()})
        old = self.command(client, 'model', 'example-two')
        self.command(client, 'model', 'example-one', request='control-0002')
        self.assertEqual(self.command(client, 'model', 'example-two'), old)
        catalog = self.command(FakeClient(client.thread, {'model/list': self.models()}), 'models')
        self.assertEqual(catalog['next']['model'], 'example-one')
        with self.assertRaisesRegex(ValueError, '같은'): self.command(client, 'model', 'example-one')

    def test_compact_timeout_is_not_replayed_and_acknowledgement_means_started(self):
        client = FakeClient(self.thread(), {'thread/compact/start': TimeoutError('fixture timeout')})
        self.assertEqual(self.command(client, 'compact')['status'], 'unknown')
        self.assertEqual(self.command(client, 'compact')['status'], 'unknown')
        client.thread['status'] = {'type': 'active', 'activeFlags': []}
        self.assertEqual(self.command(client, 'compact')['status'], 'unknown')
        self.assertEqual(methods(client).count('thread/compact/start'), 1)
        client.thread['status'] = {'type': 'idle'}
        client.outcomes['thread/compact/start'] = {}
        self.assertEqual(self.command(client, 'compact', request='control-0002')['status'], 'accepted')
        self.assertNotIn('turn/start', methods(client))

    def test_unknown_model_receipt_reads_settings_without_reapplying_or_reverting(self):
        client = FakeClient({**self.thread(), 'model': 'example-one', 'reasoningEffort': 'high'}, {'model/list': self.models()})
        save = chat._Ledger.save
        def fail_final(ledger, value):
            if value.get('result', {}).get('status') == 'configured':
                raise OSError('synthetic receipt storage failure')
            return save(ledger, value)
        for index, (command, value) in enumerate([('model', 'example-two'), ('effort', 'low')]):
            request = 'recovery-000' + str(index)
            with patch.object(chat._Ledger, 'save', fail_final):
                with self.assertRaises(OSError): self.command(client, command, value, request)
                # Even persistent receipt failure must not hide successful settings readback.
                result = self.command(client, command, value, request)
                self.assertEqual(result['status'], 'configured')
                self.assertEqual(result['next'][command], value)
            self.command(client, 'model', 'example-one', 'later-model-000' + str(index))
            if command == 'effort': self.command(client, 'effort', 'high', 'later-effort-0001')
            client.calls.clear()
            result = self.command(client, command, value, request)
            self.assertEqual(result['status'], 'rejected')
            self.assertEqual(result['next']['model'], 'example-one')
            self.assertNotIn('model/list', methods(client))
            self.assertEqual(self.writes(client), [])

    def test_unknown_model_receipt_with_failed_settings_write_requires_new_explicit_request(self):
        client = FakeClient({**self.thread(), 'model': 'example-one', 'reasoningEffort': 'high'}, {'model/list': self.models()})
        save = chat._Ledger.save
        def fail_settings(ledger, value):
            if set(value) == {'model', 'effort'}: raise OSError('synthetic settings failure')
            return save(ledger, value)
        with patch.object(chat._Ledger, 'save', fail_settings):
            with self.assertRaises(OSError): self.command(client, 'model', 'example-two')
        client.calls.clear()
        result = self.command(client, 'model', 'example-two')
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(result['next'], {})
        self.assertEqual(self.writes(client), [])
        self.assertEqual(self.command(client, 'model', 'example-two', 'fresh-control-0001')['status'], 'configured')

    def test_a_running_turn_keeps_its_model_and_damaged_settings_block_before_send(self):
        client = FakeClient({**self.thread(), 'model': 'example-one', 'reasoningEffort': 'high'}, {'model/list': self.models()})
        self.command(client, 'model', 'example-two')
        active = FakeClient(self.running())
        self.handle(active)
        sent = next(params for method, params in active.calls if method == 'turn/start')
        self.assertNotIn('model', sent); self.assertNotIn('effort', sent)
        identity = {'agent': 'codex', 'id': self.source['id'], 'home': self.source['home']}
        path = chat.ledger_root(self.home) / 'chat-receipts' / (chat._ledger_key(identity, 'model-settings') + '.json')
        path.chmod(0o644)
        fresh = FakeClient(client.thread, {'model/list': self.models()})
        args = {**self.args, 'requestId': 'different-send-0001'}
        with self.assertRaises(ValueError): self.handle(fresh, args)
        self.assertNotIn('turn/start', methods(fresh))

    def running(self, items=None):
        thread = self.thread('active')
        thread['turns'] = [{'id': 'active-1', 'status': 'inProgress', 'items': list(items or [])}]
        return thread

    def test_combined_read_receipt_reuses_one_exact_thread_snapshot(self):
        thread = self.thread()
        thread['turns'] = [{'id': 'completed-turn', 'status': 'completed', 'items': [{
            'type': 'userMessage', 'clientId': self.request, 'content': self.args['input']}]}]
        client = FakeClient(thread)
        result = self.handle(client, {'action': 'read', 'source': self.source, 'requestId': self.request})
        self.assertEqual(result['messages'][0]['clientId'], self.request)
        self.assertEqual(result['receipts'][0]['requestId'], self.request)
        self.assertEqual(result['receipts'][0]['delivery'], 'completed')
        self.assertTrue(result['receipts'][0]['readbackConfirmed'])
        self.assertEqual(methods(client), ['thread/read'])
        self.assertEqual(self.writes(client), [])

    def test_combined_receipt_matches_independent_unknown_rejected_and_acknowledged(self):
        cases = [TimeoutError(), chat.NativeRejected({'code': -32600, 'message': 'failed to prepare attachment'}), None]
        for index, error in enumerate(cases):
            with self.subTest(error=type(error).__name__):
                rid = self.request + '-' + str(index)
                args = {**self.args, 'requestId': rid}
                # None: native acknowledges turn/start, but its follow-up read still lags.
                outcomes = {'turn/start': error} if error else snapshot(self.thread())
                self.handle(FakeClient(self.thread(), outcomes=outcomes), args)
                clean = FakeClient(self.thread())
                combined = self.handle(clean, {'action': 'read', 'source': self.source, 'requestId': rid})
                standalone = self.handle(FakeClient(self.thread()), {'action': 'receipt', 'source': self.source, 'requestId': rid})
                receipt = combined['receipts'][0]
                for key in ('requestId', 'delivery', 'confirmed', 'readbackConfirmed', 'acknowledged', 'canRetry'):
                    self.assertEqual(receipt.get(key), standalone.get(key))
                self.assertEqual(receipt['delivery'], ('unknown', 'rejected', 'accepted')[index])
                self.assertEqual(combined['phase'], 'idle')
                self.assertEqual(methods(clean), ['thread/read'])
                self.assertEqual(self.writes(clean), [])
                retry = FakeClient(self.thread())
                self.handle(retry, args)
                self.assertEqual(self.writes(retry), [])

    def test_combined_receipt_matches_exact_client_id_in_running_turn(self):
        thread = self.running([{'type': 'userMessage', 'clientId': self.request, 'content': self.args['input']}])
        read = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source, 'requestId': self.request})
        self.assertEqual(read['receipts'][0]['delivery'], 'accepted')
        self.assertEqual(read['receipts'][0]['turnId'], 'active-1')
        self.assertTrue(read['receipts'][0]['readbackConfirmed'])
        self.assertNotIn('queueId', read['receipts'][0])
        other = self.handle(FakeClient(thread), {
            'action': 'read', 'source': self.source, 'requestId': self.request + '-other'})
        self.assertEqual(other['receipts'][0]['delivery'], 'unknown')
        self.assertFalse(other['receipts'][0]['confirmed'])
        for status in ('completed', 'interrupted', 'failed'):
            with self.subTest(status=status):
                thread['turns'][0]['status'] = status
                thread['status'] = {'type': 'idle', 'activeFlags': []}
                read = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source, 'requestId': self.request})
                self.assertEqual(read['receipts'][0]['delivery'], status)

    def test_invalid_combined_request_id_is_rejected_before_native_connection(self):
        with patch.object(chat, '_client') as connect:
            with self.assertRaises(ValueError):
                chat.handle({'action': 'read', 'source': self.source, 'requestId': 'x'}, home=self.home)
        connect.assert_not_called()

    def test_read_has_no_queue_fields_and_hides_native_image_sources(self):
        thread = self.running([{'type': 'userMessage', 'clientId': self.request, 'content': [
            {'type': 'text', 'text': '  본문\n둘째 줄  '},
            {'type': 'image', 'url': 'data:image/png;base64,PRIVATE'},
            {'type': 'localImage', 'path': '/example/private/image.png'}]}])
        client = FakeClient(thread)
        result = self.handle(client, {'action': 'read', 'source': self.source})
        for key in ('queue', 'queuedMessages', 'queueState'):
            self.assertNotIn(key, result)
        self.assertEqual(set(result['capabilities']), {'canRead', 'canSend', 'canAttachImages', 'canAnswerApprovals',
                                                       'canAnswerQuestions', 'reason', 'fallback'})
        self.assertTrue(result['capabilities']['canSend'])
        self.assertEqual(result['phase'], 'working')
        self.assertEqual(result['activeTurnId'], 'active-1')
        self.assertIn('둘째 줄', result['messages'][0]['text'])
        self.assertEqual([a['source'] for a in result['messages'][0]['attachments']], ['native', 'native'])
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertNotIn('/example/private', json.dumps(result))
        self.assertEqual(methods(client), ['thread/read'])
        self.assertFalse((self.home / '.sessionholic').exists())

    def test_joined_input_recovers_proven_attachment_metadata_without_loading_files(self):
        image = attachments.store(str(self.cwd), 'picture.png', b'\x89PNG\r\n\x1a\nfixture')
        file = attachments.store(str(self.cwd), 'document.txt', b'PRIVATE-FILE-CONTENT')
        client = FakeClient(self.running())
        sent = self.handle(client, {**self.args, 'attachmentIds': [image['id'], file['id']]})
        self.assertEqual(sent['turnId'], 'active-1')
        with patch.object(attachments, 'resolve', side_effect=AssertionError('history read must not read files')):
            read = self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})
        row = next(message for message in read['messages'] if message.get('clientId') == self.request)
        self.assertEqual(row['attachments'], sent['attachments'])
        self.assertNotIn('PRIVATE-FILE-CONTENT', json.dumps(read))
        self.assertNotIn(str(self.cwd), json.dumps(row['attachments']))

    def test_32_attachments_survive_native_send_and_proven_history_33_is_rejected(self):
        files = [attachments.store(str(self.cwd), f'file-{n}.txt', b'fixture') for n in range(32)]
        client = FakeClient(self.thread())
        sent = self.handle(client, {**self.args, 'attachmentIds': [file['id'] for file in files]})
        self.assertEqual(len(self.writes(client)[0][1]['input']), 33)
        self.assertEqual(len(sent['attachments']), 32)
        with patch.object(attachments, 'resolve', side_effect=AssertionError('history must not read files')):
            read = self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})
        row = next(message for message in read['messages'] if message.get('clientId') == self.request)
        self.assertEqual(len(row['attachments']), 32)
        extra = attachments.store(str(self.cwd), 'extra.txt', b'fixture')
        rejected = FakeClient(self.thread())
        with self.assertRaises(ValueError):
            self.handle(rejected, {**self.args, 'attachmentIds': [file['id'] for file in files] + [extra['id']]})
        self.assertEqual(self.writes(rejected), [])

    def test_batch_receipts_reuse_one_snapshot_beyond_display_window(self):
        completed, unknown, running = self.request + '-done', self.request + '-unknown', self.request + '-running'
        thread = self.thread('active')
        thread['turns'] = [{'id': 'completed-turn', 'status': 'completed', 'items': [
            {'type': 'userMessage', 'clientId': completed, 'content': self.args['input']},
            *[{'type': 'agentMessage', 'text': str(i)} for i in range(100)]]},
            {'id': 'active-1', 'status': 'inProgress', 'items': [
                {'type': 'userMessage', 'clientId': running, 'content': self.args['input']}]}]
        client = FakeClient(thread)
        read = self.handle(client, {'action': 'read', 'source': self.source, 'requestId': completed,
                                    'requestIds': [completed, unknown, running]})
        self.assertEqual([r['delivery'] for r in read['receipts']], ['completed', 'unknown', 'accepted'])
        self.assertEqual([r['turnId'] for r in read['receipts']], ['completed-turn', None, 'active-1'])
        self.assertNotIn(completed, [m.get('clientId') for m in read['messages']])
        for key in ('queue', 'queuedMessages', 'queueState'):
            self.assertNotIn(key, read)
        self.assertEqual(methods(client), ['thread/read'])
        for ids in ([self.request] * 21, ['invalid'], None):
            with patch.object(chat, '_client') as connect:
                with self.assertRaises(ValueError):
                    chat.handle({'action': 'read', 'source': self.source, 'requestIds': ids}, home=self.home)
                connect.assert_not_called()

    def test_acknowledged_send_missing_from_later_snapshot_is_not_fresh_readback(self):
        client = FakeClient(self.thread())
        sent = self.handle(client)
        self.assertTrue(sent['readbackConfirmed'])
        clean = FakeClient(self.thread())
        read = self.handle(clean, {'action': 'read', 'source': self.source, 'requestIds': [self.request]})
        receipt = read['receipts'][0]
        self.assertTrue(receipt['confirmed'])
        self.assertEqual(receipt['delivery'], 'accepted')
        self.assertFalse(receipt['currentSnapshotConfirmed'])
        self.assertFalse(receipt['readbackConfirmed'])
        self.assertEqual(self.writes(clean), [])

    def test_send_and_read_never_consult_native_queue_or_steer(self):
        failing = collector.RpcError('fixture queue unavailable')
        outcomes = {method: failing for method in QUEUE_METHODS}
        client = FakeClient(self.thread(), outcomes=outcomes)
        sent = self.handle(client)
        self.assertEqual(sent['delivery'], 'accepted')
        self.assertTrue(sent['readbackConfirmed'])
        reader = FakeClient(client.thread, outcomes=outcomes)
        read = self.handle(reader, {'action': 'read', 'source': self.source, 'requestId': self.request})
        self.assertEqual(read['receipts'][0]['delivery'], 'accepted')
        for key in ('queue', 'queuedMessages', 'queueState'):
            self.assertNotIn(key, read)
        self.assertEqual(methods(client), ['thread/read', 'turn/start', 'thread/read'])
        self.assertEqual(methods(reader), ['thread/read'])

    def test_unknown_turn_status_keeps_conversation_readable_but_locks_input(self):
        thread = self.thread()
        thread['turns'] = [{'id': 'future-turn', 'status': 'pausedForReview', 'items': [{
            'type': 'userMessage', 'clientId': self.request, 'content': self.args['input']}]}]
        read = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source, 'requestId': self.request})
        self.assertEqual(read['messages'][0]['text'], 'fixture message')
        self.assertEqual(read['messages'][0]['turnStatus'], 'pausedForReview')
        self.assertEqual(read['phase'], 'unknown')
        self.assertFalse(read['capabilities']['canSend'])
        self.assertFalse(read['capabilities']['canAttachImages'])
        self.assertIn('새 실행 상태', read['capabilities']['reason'])
        # The user item itself was received even though the board cannot name the new state.
        self.assertEqual(read['receipts'][0]['delivery'], 'accepted')
        client = FakeClient(thread)
        sent = self.handle(client, {**self.args, 'requestId': self.request + '-new'})
        self.assertEqual(sent['delivery'], 'rejected')
        self.assertEqual(sent['reason'], read['capabilities']['reason'])
        self.assertEqual(self.writes(client), [])
        for turns in ([{'id': 'x', 'status': 5, 'items': []}], [{'id': 'x', 'items': []}], ['not-a-turn']):
            with self.subTest(turns=turns):
                bad = self.thread()
                bad['turns'] = turns
                with self.assertRaises(ValueError):
                    self.handle(FakeClient(bad), {'action': 'read', 'source': self.source})

    def test_attachment_manifest_survives_read_and_does_not_resolve_files_again(self):
        image = attachments.store(str(self.cwd), 'picture.png', b'\x89PNG\r\n\x1a\nfixture')
        file = attachments.store(str(self.cwd), 'document.txt', b'FILE-CONTENT-PRIVATE')
        client = FakeClient(self.thread())
        sent = self.handle(client, {**self.args, 'attachmentIds': [image['id'], file['id']]})
        expected = sent['attachments']
        self.assertEqual([a['name'] for a in expected], ['picture.png', 'document.txt'])
        self.assertEqual([a['kind'] for a in expected], ['image', 'file'])
        with patch.object(attachments, 'resolve', side_effect=AssertionError('history must not load attachments')):
            read = self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})
            receipt = self.handle(FakeClient(client.thread), {'action': 'receipt', 'source': self.source, 'requestId': self.request})
        self.assertEqual(read['messages'][0]['attachments'], expected)
        self.assertEqual(receipt['attachments'], expected)
        self.assertTrue(receipt['readbackConfirmed'])
        records = list((self.home / '.sessionholic/chat-receipts').glob('*.json'))
        self.assertNotIn(str(self.cwd), records[0].read_text())
        self.assertNotIn('FILE-CONTENT-PRIVATE', records[0].read_text())
        self.assertEqual(records[0].stat().st_mode & 0o777, 0o600)

    def test_unknown_attachment_receipt_is_not_history_until_exact_client_readback(self):
        file = attachments.store(str(self.cwd), 'document.txt', b'fixture')
        client = FakeClient(self.thread(), outcomes={'turn/start': TimeoutError()})
        args = {**self.args, 'attachmentIds': [file['id']]}
        sent = self.handle(client, args)
        self.assertEqual(sent['delivery'], 'unknown')
        self.assertFalse(sent['confirmed'])
        clean = FakeClient(self.thread())
        self.assertEqual(self.handle(clean, {'action': 'read', 'source': self.source})['messages'], [])
        receipt = self.handle(clean, {'action': 'receipt', 'source': self.source, 'requestId': self.request})
        self.assertEqual(receipt['attachments'], sent['attachments'])
        submitted = next(params['input'] for method, params in client.calls if method == 'turn/start')
        same_text = {'type': 'userMessage', 'clientId': self.request + '-different', 'content': submitted}
        exact = {**same_text, 'clientId': self.request}
        text_only = {**exact, 'content': self.args['input']}
        clean.thread['turns'] = [{'id': 'same-turn', 'status': 'completed', 'items': [same_text, text_only, exact]}]
        rows = self.handle(clean, {'action': 'read', 'source': self.source})['messages']
        self.assertNotIn('attachments', rows[0])
        self.assertNotIn('attachments', rows[1])
        self.assertEqual(rows[2]['attachments'], sent['attachments'])
        self.assertEqual(self.writes(clean), [])

    def test_legacy_mixed_image_read_is_read_only_and_malformed_manifest_falls_back(self):
        content = self.args['input'] + [{'type': 'localImage', 'path': '/example/private/image.png'}]
        thread = self.thread()
        thread['turns'] = [{'id': 'legacy-turn', 'status': 'completed', 'items': [{'type': 'userMessage', 'clientId': self.request, 'content': content}]}]
        rows = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source})['messages']
        self.assertEqual(rows[0]['text'], 'fixture message')
        self.assertEqual(rows[0]['attachments'][0]['source'], 'native')
        self.assertFalse((self.home / '.sessionholic').exists())
        identity = {k: self.source[k] for k in ('agent', 'home', 'id')}
        with chat._Ledger(identity, self.request, self.home) as ledger:
            ledger.save({'attachments': [{'path': '/example/private/bad', 'name': 'wrong'}]})
        before = sorted((self.home / '.sessionholic/chat-receipts').iterdir())
        rows = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source})['messages']
        self.assertEqual(rows[0]['attachments'][0]['source'], 'native')
        self.assertNotIn('private', json.dumps(rows))
        self.assertEqual(sorted((self.home / '.sessionholic/chat-receipts').iterdir()), before)

    def test_attachment_chips_require_each_exact_native_input_not_similar_paths(self):
        first = attachments.store(str(self.cwd), 'first.txt', b'first fixture')
        second = attachments.store(str(self.cwd), 'second.txt', b'second fixture')
        client = FakeClient(self.thread())
        sent = self.handle(client, {**self.args, 'attachmentIds': [first['id'], second['id']]})
        submitted = client.thread['turns'][0]['items'][0]['content']
        item = client.thread['turns'][0]['items'][0]
        # One retained marker proves only that file, never the other attempted file.
        item['content'] = submitted[:2]
        read = self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})
        self.assertEqual([a['id'] for a in read['messages'][0]['attachments']], [first['id']])
        # A marker appearing inside another text block is not an exact input.
        item['content'] = [{'type': 'text', 'text': 'quoted example: ' + submitted[1]['text']}]
        read = self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})
        self.assertNotIn('attachments', read['messages'][0])
        receipt = self.handle(FakeClient(client.thread), {'action': 'receipt', 'source': self.source, 'requestId': self.request})
        self.assertEqual(receipt['attachments'], sent['attachments'])

    def test_image_named_chip_needs_exact_local_image_and_legacy_proof_is_optional(self):
        image = attachments.store(str(self.cwd), 'picture.png', b'\x89PNG\r\n\x1a\nfixture')
        client = FakeClient(self.thread())
        self.handle(client, {**self.args, 'attachmentIds': [image['id']]})
        item = client.thread['turns'][0]['items'][0]
        original = list(item['content'])
        for unrelated in ({'type': 'localImage', 'path': '/example/other/image.png'},
                          {'type': 'image', 'url': 'https://example.com/image.png'}):
            with self.subTest(unrelated=unrelated['type']):
                item['content'] = self.args['input'] + [unrelated]
                read = self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})
                self.assertEqual(read['messages'][0]['attachments'][0]['source'], 'native')
                self.assertIsNone(read['messages'][0]['attachments'][0]['id'])
        # Old records without input evidence remain readable receipts, but cannot name an image.
        record_path = next((self.home / '.sessionholic/chat-receipts').glob('*.json'))
        record = json.loads(record_path.read_text())
        record.pop('attachmentEvidence')
        record_path.write_text(json.dumps(record))
        item['content'] = original
        read = self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})
        self.assertEqual(read['messages'][0]['attachments'][0]['source'], 'native')
        receipt = self.handle(FakeClient(client.thread), {'action': 'receipt', 'source': self.source, 'requestId': self.request})
        self.assertEqual(receipt['attachments'][0]['id'], image['id'])

    def test_duplicate_user_text_cannot_stand_in_for_missing_attachment_input(self):
        file = attachments.store(str(self.cwd), 'document.txt', b'fixture')
        marker = {'type': 'text', 'text': '첨부 파일: ' + json.dumps(file['path'], ensure_ascii=False)}
        client = FakeClient(self.thread())
        self.handle(client, {**self.args, 'input': [marker], 'attachmentIds': [file['id']]})
        item = client.thread['turns'][0]['items'][0]
        self.assertEqual(item['content'], [marker, marker])
        self.assertEqual(self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})['messages'][0]['attachments'][0]['id'], file['id'])
        item['content'] = [marker]
        self.assertNotIn('attachments', self.handle(FakeClient(client.thread), {'action': 'read', 'source': self.source})['messages'][0])

    def test_final_ledger_save_failure_after_acceptance_reports_pending_without_raising(self):
        file = attachments.store(str(self.cwd), 'document.txt', b'fixture')
        client = FakeClient(self.thread())
        args = {**self.args, 'attachmentIds': [file['id']]}
        original = chat._Ledger.save
        count = [0]
        def save(ledger, value):
            count[0] += 1
            if count[0] == 2:
                raise OSError('fixture disk failure after native acceptance')
            return original(ledger, value)
        with patch.object(chat._Ledger, 'save', save):
            sent = self.handle(client, args)
        self.assertEqual(count[0], 2)
        self.assertIs(sent['ledgerPending'], True)
        self.assertTrue(sent['acknowledged'])
        self.assertTrue(sent['confirmed'])
        self.assertEqual(sent['delivery'], 'accepted')
        self.assertEqual(sent['attachments'][0]['id'], file['id'])
        self.assertEqual([m for m, _ in self.writes(client)], ['turn/start'])
        fresh = FakeClient(client.thread)
        receipt = self.handle(fresh, {'action': 'receipt', 'source': self.source, 'requestId': self.request})
        self.assertTrue(receipt['confirmed'])
        self.assertEqual(receipt['attachments'][0]['id'], file['id'])
        self.assertEqual(self.writes(fresh), [])
        # The pre-send reservation still forbids a resend while native history lags.
        lagging = FakeClient(self.thread())
        again = self.handle(lagging, args)
        self.assertEqual(again['delivery'], 'unknown')
        self.assertEqual(self.writes(lagging), [])

    def test_metadata_lookups_are_bounded_to_display_window(self):
        thread = self.thread()
        thread['turns'] = [{'id': str(index), 'status': 'completed', 'items': [{
            'type': 'userMessage', 'clientId': 'fixture-request-' + str(index),
            'content': [{'type': 'text', 'text': str(index)}]}]} for index in range(200)]
        with patch.object(chat, '_history_attachments', return_value=[]) as lookup:
            rows = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source})['messages']
        self.assertEqual(lookup.call_count, collector.MESSAGE_LIMIT)
        self.assertEqual([r['text'] for r in rows], [str(i) for i in range(200 - collector.MESSAGE_LIMIT, 200)])
        # One turn of commands longer than the window reads none of the rows it leaves out.
        thread['turns'] = [{'id': 'long', 'status': 'completed', 'items': [
            {'type': 'userMessage', 'clientId': 'fixture-request-long', 'content': [{'type': 'text', 'text': 'ask'}]}]
            + [{'type': 'commandExecution', 'command': 'ls'}] * 1000}]
        with patch.object(chat, '_history_attachments', return_value=[]) as lookup:
            result = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source})
        self.assertEqual((lookup.call_count, len(result['messages']), result['olderOmitted']), (0, collector.ROW_LIMIT, True))

    def test_idle_send_starts_new_turn_with_exact_client_id(self):
        client = FakeClient(self.thread())
        result = self.handle(client)
        self.assertEqual(result['delivery'], 'accepted')
        self.assertTrue(result['acknowledged'])
        self.assertTrue(result['readbackConfirmed'])
        self.assertEqual(result['turnId'], 'turn-1')
        self.assertEqual(result['phase'], 'working')
        self.assertNotIn('queueId', result)
        self.assertEqual([m for m, _ in self.writes(client)], ['turn/start'])
        params = self.writes(client)[0][1]
        self.assertEqual(set(params), {'threadId', 'input', 'clientUserMessageId'})
        self.assertEqual(params['threadId'], self.source['id'])
        self.assertEqual(params['clientUserMessageId'], self.request)
        self.assertEqual(params['input'], self.args['input'])
        self.assertEqual(len(client.thread['turns']), 1)

    def test_running_turn_send_joins_same_turn_with_one_turn_start(self):
        thread = self.running([{'type': 'userMessage', 'clientId': 'earlier-request-1',
                                'content': [{'type': 'text', 'text': 'earlier'}]}])
        client = FakeClient(thread)
        result = self.handle(client)
        self.assertEqual(result['delivery'], 'accepted')
        self.assertTrue(result['acknowledged'])
        self.assertTrue(result['readbackConfirmed'])
        self.assertEqual(result['turnId'], 'active-1')
        self.assertEqual(result['phase'], 'working')
        self.assertEqual([m for m, _ in self.writes(client)], ['turn/start'])
        self.assertEqual(set(self.writes(client)[0][1]), {'threadId', 'input', 'clientUserMessageId'})
        self.assertEqual(len(thread['turns']), 1)
        self.assertEqual([item['clientId'] for item in thread['turns'][0]['items']], ['earlier-request-1', self.request])
        read = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source})
        self.assertEqual([m['text'] for m in read['messages']], ['earlier', 'fixture message'])
        self.assertEqual({m['turnId'] for m in read['messages']}, {'active-1'})

    def test_not_steerable_running_turn_is_rejected_once_and_never_resent(self):
        errors = [{'code': -32600, 'message': 'private fixture /review',
                   'data': {'codexErrorInfo': {'activeTurnNotSteerable': {'turnKind': 'review'}}}},
                  {'code': -32600, 'message': 'Active turn is not steerable: private fixture'}]
        for index, error in enumerate(errors):
            with self.subTest(index=index):
                rid = self.request + '-steer-' + str(index)
                args = {**self.args, 'requestId': rid}
                thread = self.running()
                client = FakeClient(thread, outcomes={'turn/start': chat.NativeRejected(error)})
                result = self.handle(client, args)
                self.assertEqual(result['delivery'], 'rejected')
                self.assertEqual(result['reason'], chat.NOT_STEERABLE)
                self.assertEqual(result['nativeErrorCategory'], 'notSteerable')
                self.assertFalse(result['acknowledged'])
                self.assertFalse(result['confirmed'])
                self.assertFalse(result['canRetry'])
                self.assertNotIn('private fixture', json.dumps(result))
                self.assertEqual([m for m, _ in self.writes(client)], ['turn/start'])
                self.assertEqual(thread['turns'][0]['items'], [])
                clean = FakeClient(thread)
                self.assertEqual(self.handle(clean, args)['delivery'], 'rejected')
                receipt = self.handle(clean, {'action': 'receipt', 'source': self.source, 'requestId': rid})
                self.assertEqual(receipt['delivery'], 'rejected')
                self.assertEqual(receipt['reason'], chat.NOT_STEERABLE)
                self.assertEqual(self.writes(clean), [])

    def test_native_rejection_categories_never_echo_native_text(self):
        cases = [({'code': -32600, 'message': 'private', 'data': {'kind': 'activeTurnNotSteerable'}}, 'notSteerable'),
                 ({'code': -32600, 'message': 'Turn is NOT STEERABLE private'}, 'notSteerable'),
                 ({'code': -32602, 'message': 'failed to prepare attachment private'}, 'attachment'),
                 ({'code': -32602, 'message': 'input is too large private'}, 'inputTooLarge'),
                 ({'code': 'not-int', 'message': 'private', 'data': ['other']}, 'nativeRejected')]
        for error, category in cases:
            with self.subTest(category=category, error=error):
                rejected = chat.NativeRejected(error)
                self.assertEqual(rejected.category, category)
                self.assertNotIn('private', str(rejected))
        self.assertIsNone(chat.NativeRejected({'code': 'not-int'}).code)

    def test_legacy_mode_fields_never_select_steer_or_expected_turn(self):
        client = FakeClient(self.running())
        result = self.handle(client, {**self.args, 'mode': 'steer', 'expectedTurnId': 'wrong-turn'})
        self.assertEqual(result['delivery'], 'accepted')
        self.assertEqual(result['turnId'], 'active-1')
        self.assertEqual([m for m, _ in self.writes(client)], ['turn/start'])
        self.assertNotIn('expectedTurnId', self.writes(client)[0][1])
        # The digest covers only the input, so the same request with other legacy fields stays read-only.
        again = FakeClient(self.running())
        self.assertEqual(self.handle(again, {**self.args, 'mode': 'queue'})['delivery'], 'accepted')
        self.assertEqual(self.writes(again), [])

    def test_codex_read_and_capabilities_report_the_helper_deadline(self):
        for action in ('read', 'capabilities'):
            with self.subTest(action=action), patch.object(chat, '_client', side_effect=socket.timeout('timed out')):
                with self.assertRaises(TimeoutError) as caught:
                    chat.handle({'action': action, 'source': self.source}, home=self.home)
                self.assertEqual(str(caught.exception), chat.native.DEADLINE_EXCEEDED)

    def test_unknown_delivery_stays_read_only_on_repeated_request(self):
        client = FakeClient(self.thread(), outcomes={'turn/start': socket.timeout('timed out')})
        first = self.handle(client)
        self.assertEqual(first['delivery'], 'unknown')
        self.assertFalse(first['canRetry'])
        clean = FakeClient(self.thread())
        second = self.handle(clean)
        self.assertEqual(second['delivery'], 'unknown')
        self.assertEqual(self.writes(clean), [])
        records = list((self.home / '.sessionholic/chat-receipts').glob('*.json'))
        self.assertEqual(len(records), 1)
        self.assertNotIn('fixture message', records[0].read_text())
        self.assertNotIn(str(self.cwd), records[0].read_text())

    def test_deadline_before_readback_keeps_the_acknowledged_turn(self):
        thread = self.thread()

        def read(params):
            if thread['turns']:
                raise chat.native.RequestNotSent('readback request blocked by deadline')
            return {'thread': thread}

        client = FakeClient(thread, outcomes={'thread/read': read})
        result = self.handle(client)
        self.assertEqual((result['delivery'], result['acknowledged'], result['readbackConfirmed']),
                         ('accepted', True, False))
        clean = FakeClient(self.thread())
        self.assertEqual(self.handle(clean)['delivery'], 'accepted')
        self.assertEqual(self.writes(clean), [])

    def test_explicit_native_attachment_rejection_is_preserved_without_retry(self):
        error = chat.NativeRejected({'code': -32600, 'message': 'failed to prepare attachment: fixture private path'})
        client = FakeClient(self.thread(), outcomes={'turn/start': error})
        result = self.handle(client)
        self.assertEqual(result['delivery'], 'rejected')
        self.assertEqual(result['nativeErrorCode'], -32600)
        self.assertEqual(result['nativeErrorCategory'], 'attachment')
        self.assertNotIn('fixture private path', json.dumps(result))
        clean = FakeClient(self.thread())
        self.assertEqual(self.handle(clean)['delivery'], 'rejected')
        receipt = self.handle(clean, {'action': 'receipt', 'source': self.source, 'requestId': self.request})
        self.assertEqual(receipt['delivery'], 'rejected')
        self.assertEqual(self.writes(clean), [])

    def test_acknowledged_receipt_survives_native_history_lag_without_retry(self):
        # The follow-up read is a static snapshot that does not yet contain the input.
        client = FakeClient(self.thread(), outcomes=snapshot(self.thread()))
        result = self.handle(client)
        self.assertEqual(result['delivery'], 'accepted')
        self.assertTrue(result['acknowledged'])
        self.assertTrue(result['confirmed'])
        self.assertFalse(result['readbackConfirmed'])
        self.assertEqual(result['turnId'], 'turn-1')
        self.assertEqual([m for m, _ in self.writes(client)], ['turn/start'])
        clean = FakeClient(self.thread('active'))
        receipt = self.handle(clean, {'action': 'receipt', 'source': self.source, 'requestId': self.request})
        self.assertTrue(receipt['confirmed'])
        self.assertFalse(receipt['readbackConfirmed'])
        self.assertEqual(self.writes(clean), [])
        retry = FakeClient(self.thread())
        self.assertEqual(self.handle(retry)['delivery'], 'accepted')
        self.assertEqual(self.writes(retry), [])

    def test_same_request_different_content_is_rejected(self):
        self.handle(FakeClient(self.thread()))
        altered = {**self.args, 'input': [{'type': 'text', 'text': 'other fixture'}]}
        client = FakeClient(self.thread())
        with self.assertRaises(ValueError):
            self.handle(client, altered)
        self.assertEqual(self.writes(client), [])

    def test_existing_native_history_for_request_prevents_mutation(self):
        thread = self.running([{'type': 'userMessage', 'clientId': self.request, 'content': []}])
        client = FakeClient(thread)
        result = self.handle(client)
        self.assertEqual(result['delivery'], 'accepted')
        self.assertEqual(result['turnId'], 'active-1')
        self.assertEqual(self.writes(client), [])
        thread['turns'] = [{'id': 'prior-turn', 'status': 'completed', 'items': [{
            'type': 'userMessage', 'clientId': self.request, 'content': []}]}]
        client = FakeClient(thread)
        self.assertEqual(self.handle(client)['delivery'], 'completed')
        self.assertEqual(self.writes(client), [])

    def test_read_returns_message_turn_status_and_cwd(self):
        thread = self.thread('active')
        thread['turns'] = [{'id': 't', 'status': 'inProgress', 'items': [{
            'type': 'userMessage', 'id': 'i', 'clientId': self.request,
            'content': self.args['input']}]}]
        client = FakeClient(thread)
        result = self.handle(client, {'action': 'read', 'source': self.source})
        self.assertEqual(result['cwd'], str(self.cwd))
        self.assertEqual(result['messages'][0]['clientId'], self.request)
        self.assertEqual(result['messages'][0]['turnStatus'], 'inProgress')
        self.assertEqual(self.writes(client), [])

    def test_exact_identity_profile_and_thread_are_required(self):
        for change in ({'id': '../other'}, {'home': '.codex/../other'}):
            with self.assertRaises(ValueError):
                chat.handle({**self.args, 'source': {**self.source, **change}}, home=self.home)
        thread = self.thread()
        thread['id'] = str(uuid.uuid4())
        client = FakeClient(thread)
        with self.assertRaises(ValueError):
            self.handle(client)
        self.assertEqual(self.writes(client), [])

    def test_unloaded_missing_direct_input_and_vendor_remote_fail_closed(self):
        for kind, direct, source in [('notLoaded', True, 'cli'), ('idle', None, 'cli'),
                                     ('idle', False, 'cli'), ('idle', True, {'custom': 'vendorRemote'})]:
            thread = self.thread(kind, direct)
            thread['source'] = source
            client = FakeClient(thread)
            result = self.handle(client)
            self.assertFalse(result['capabilities']['canSend'])
            self.assertEqual(result['delivery'], 'rejected')
            self.assertEqual(self.writes(client), [])

    def test_stale_cwd_never_submits(self):
        client = FakeClient(self.thread())
        args = {**self.args, 'source': {**self.source, 'cwd': str(self.home)}}
        with self.assertRaises(ValueError):
            self.handle(client, args)
        self.assertEqual(self.writes(client), [])

    def test_attachments_resolve_by_id_on_actual_host_and_use_native_images(self):
        image = attachments.store(str(self.cwd), 'picture.png', b'\x89PNG\r\n\x1a\nfixture')
        file = attachments.store(str(self.cwd), 'document.txt', b'file fixture')
        client = FakeClient(self.thread())
        result = self.handle(client, {**self.args, 'attachmentIds': [image['id'], file['id']]})
        self.assertTrue(result['readbackConfirmed'])
        inputs = self.writes(client)[0][1]['input']
        self.assertEqual(inputs[1], {'type': 'localImage', 'path': image['path']})
        self.assertEqual(inputs[2]['type'], 'text')
        self.assertIn(json.dumps(file['path']), inputs[2]['text'])

    def test_missing_or_tampered_attachment_never_submits(self):
        client = FakeClient(self.thread())
        with self.assertRaises(ValueError):
            self.handle(client, {**self.args, 'attachmentIds': ['f' * 32]})
        self.assertEqual(self.writes(client), [])
        file = attachments.store(str(self.cwd), 'doc.txt', b'fixture')
        os.chmod(file['path'], 0o600)
        Path(file['path']).write_text('tampered')
        with self.assertRaises(ValueError):
            self.handle(client, {**self.args, 'attachmentIds': [file['id']]})
        self.assertEqual(self.writes(client), [])

    def test_attachment_only_message_is_supported(self):
        file = attachments.store(str(self.cwd), 'doc.txt', b'fixture')
        client = FakeClient(self.thread())
        result = self.handle(client, {**self.args, 'input': [], 'attachmentIds': [file['id']]})
        self.assertTrue(result['readbackConfirmed'])
        self.assertEqual(len(self.writes(client)[0][1]['input']), 1)

    def test_rpc_notification_request_does_not_answer_approval_or_echo_error(self):
        client = object.__new__(chat.ChatAppServer)
        client.next_id, client.native_requests = 0, []
        messages = iter([json.dumps({'id': 51, 'method': 'item/commandExecution/requestApproval',
                                    'params': {'command': 'private fixture'}}).encode(),
                         json.dumps({'id': 1, 'error': {'message': 'private fixture'}}).encode()])
        with patch.object(client, '_send') as send, patch.object(client, '_message', side_effect=lambda: next(messages)):
            with self.assertRaises(collector.RpcError) as error:
                client.call('initialize', {'clientInfo': {'name': 'fixture'}})
        self.assertNotIn('private fixture', str(error.exception))
        self.assertEqual(send.call_count, 1)
        sent = json.loads(send.call_args.args[1])
        self.assertTrue(sent['params']['capabilities']['experimentalApi'])
        self.assertEqual(client.native_requests, ['item/commandExecution/requestApproval'])

    def test_board_claude_uuid_binding_requires_unique_interactive_session_and_cwd(self):
        sid = str(uuid.uuid4())
        source = {'agent': 'claude', 'home': '.claude', 'id': sid, 'sessionId': sid,
                  'kind': 'interactive', 'cwd': str(self.cwd)}
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        transcript = folder / (sid + '.jsonl')
        transcript.write_text(json.dumps({'type': 'user', 'message': {'content': 'fixture'}}) + '\n')
        row = {'sessionId': sid, 'kind': 'interactive',
               'state': 'idle', 'status': 'idle', 'cwd': str(self.cwd)}
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()):
            result = chat.handle({'action': 'read', 'source': source}, home=self.home)
            self.assertEqual(result['messages'][0]['text'], 'fixture')
            self.assertEqual(result['cwd'], str(self.cwd))
            for changed in ({'sessionId': 'other'}, {'cwd': str(self.home)}, {'kind': 'background'}):
                with self.assertRaises(ValueError):
                    chat.handle({'action': 'read', 'source': {**source, **changed}}, home=self.home)
            transcript.unlink()
            with self.assertRaisesRegex(ValueError, '대화 기록을 확인하지 못했습니다'):
                chat.handle({'action': 'read', 'source': source}, home=self.home)
            result = chat.handle({'action': 'read', 'source': source, 'allowMissingTranscript': True}, home=self.home)
            self.assertEqual(result['messages'], [])
            self.assertTrue(result['conversationUnavailable'])
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                patch.object(chat.native, '_claude_run', return_value=json.dumps([row, {**row, 'id': 'duplicate'}]).encode()):
            with self.assertRaises(ValueError):
                chat.handle({'action': 'read', 'source': source}, home=self.home)

    def test_a_claude_session_is_never_prompted_only_when_its_status_and_every_folder_say_so(self):
        sid = str(uuid.uuid4())
        source = {'agent': 'claude', 'home': '.claude', 'id': sid, 'sessionId': sid, 'kind': 'interactive', 'cwd': str(self.cwd)}
        root = self.home / '.claude/projects'
        (root / 'p').mkdir(parents=True)
        (root / 'q').mkdir()
        new = {'sessionId': sid, 'kind': 'interactive', 'state': 'idle', 'status': 'idle', 'cwd': str(self.cwd),
               'startedAt': 1_797_000_000_050, 'statusUpdatedAt': 1_797_000_000_000}

        def read(row=new):
            with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                    patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()):
                return chat.handle({'action': 'read', 'source': source, 'allowMissingTranscript': True}, home=self.home)
        seen = read()
        self.assertEqual((seen['neverPrompted'], seen['startedAt'], seen['claudeStatus']), (True, 1_797_000_000.05, 'idle'))
        for name, row in {'had a turn': {**new, 'statusUpdatedAt': new['startedAt'] + 60_000},
                          'no start': {k: v for k, v in new.items() if k != 'startedAt'},
                          'no change time': {k: v for k, v in new.items() if k != 'statusUpdatedAt'},
                          'not a time': {**new, 'statusUpdatedAt': True}}.items():
            with self.subTest(name):
                self.assertNotIn('neverPrompted', read(row))
        with self.subTest('two files of one conversation'):
            for folder in 'pq':
                (root / folder / (sid + '.jsonl')).write_text('{}\n')
            self.assertNotIn('neverPrompted', read())
            (root / 'q' / (sid + '.jsonl')).unlink()
        with self.subTest('a file that is not followed'):
            (root / 'p' / (sid + '.jsonl')).unlink()
            (root / 'p' / (sid + '.jsonl')).symlink_to(root / 'gone')
            self.assertNotIn('neverPrompted', read())
            (root / 'p' / (sid + '.jsonl')).unlink()
        self.assertTrue(read()['neverPrompted'])
        listdir = os.listdir
        with self.subTest('a folder that cannot be read'), patch.object(
                chat.os, 'listdir', side_effect=lambda path: (_ for _ in ()).throw(PermissionError()) if str(path).endswith('/q') else listdir(path)):
            self.assertNotIn('neverPrompted', read())
        with self.subTest('no folder at all'):
            (root / 'p').rmdir(), (root / 'q').rmdir(), root.rmdir()
            self.assertNotIn('neverPrompted', read())

    def test_unlisted_claude_session_reads_its_own_saved_transcript_only(self):
        sid = str(uuid.uuid4())
        source = {'host': 'local', 'agent': 'claude', 'home': None, 'id': sid, 'sessionId': sid,
                  'kind': 'interactive', 'listedKind': 'interactive', 'cwd': str(self.cwd)}
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        transcript = folder / (sid + '.jsonl')
        transcript.write_text(json.dumps({'type': 'user', 'sessionId': sid, 'cwd': str(self.cwd),
                                          'message': {'content': 'fixture saved'}}) + '\n')
        unrelated = {'id': 'w0rker99', 'sessionId': str(uuid.uuid4()), 'kind': 'interactive',
                     'state': 'idle', 'cwd': str(self.cwd)}

        def agents(rows):
            return patch.object(chat.native, '_claude_run', return_value=json.dumps(rows).encode())
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'):
            with agents([unrelated]):
                result = chat.handle({'action': 'read', 'source': source}, home=self.home)
                self.assertEqual(result['phase'], 'closed')
                self.assertTrue(result['sessionNotListed'])
                self.assertFalse(result['capabilities']['canSend'])
                self.assertEqual(result['messages'][0]['text'], 'fixture saved')
                # Sending or its capabilities never take the saved transcript as a running session.
                for action in ('capabilities', 'send'):
                    with self.assertRaisesRegex(ValueError, '정확한 원본 Claude 세션'):
                        chat.handle({'action': action, 'source': source, 'requestId': self.request}, home=self.home)
                # Another folder, or a transcript naming another conversation or folder, is not it.
                with self.assertRaises(ValueError):
                    chat.handle({'action': 'read', 'source': {**source, 'cwd': str(self.home)}}, home=self.home)
            # Listed in another kind or folder, or a list not read: no saved fallback.
            for rows in ([{**unrelated, 'sessionId': sid, 'kind': 'background'}],
                         [{**unrelated, 'sessionId': sid, 'cwd': str(self.home)}], {'rows': []}):
                with agents(rows), self.assertRaises(ValueError):
                    chat.handle({'action': 'read', 'source': source}, home=self.home)
            transcript.write_text(json.dumps({'type': 'user', 'sessionId': sid, 'cwd': str(self.home),
                                              'message': {'content': 'moved'}}) + '\n')
            with agents([unrelated]), self.assertRaises(ValueError):
                chat.handle({'action': 'read', 'source': source}, home=self.home)

    def test_resumed_claude_session_under_a_new_worker_id_matches_by_conversation(self):
        sid = str(uuid.uuid4())
        source = {'agent': 'claude', 'home': '.claude', 'id': 'oldw0rk1', 'sessionId': sid,
                  'kind': 'interactive', 'cwd': str(self.cwd)}
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        (folder / (sid + '.jsonl')).write_text(json.dumps({'type': 'user', 'message': {'content': 'fixture'}}) + '\n')
        row = {'id': 'neww0rk2', 'sessionId': sid, 'kind': 'interactive', 'state': 'idle', 'cwd': str(self.cwd)}
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'):
            with patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()):
                self.assertEqual(chat.handle({'action': 'capabilities', 'source': source}, home=self.home)['phase'], 'idle')
            # A resume that came up as another conversation (a copy) is never taken for it.
            with patch.object(chat.native, '_claude_run', return_value=json.dumps(
                    [{**row, 'sessionId': str(uuid.uuid4())}]).encode()):
                with self.assertRaises(ValueError):
                    chat.handle({'action': 'capabilities', 'source': source}, home=self.home)

    def test_claude_read_rejects_reused_worker_id_for_another_transcript(self):
        requested_sid, current_sid = str(uuid.uuid4()), str(uuid.uuid4())
        source = {'agent': 'claude', 'id': 'fixture-worker', 'kind': 'interactive',
                  'listedKind': 'interactive', 'cwd': str(self.cwd), 'sessionId': requested_sid}
        row = {key: source[key] for key in ('id', 'kind', 'cwd', 'sessionId')}
        rows = [{**row, 'kind': 'background'}, {**row, 'sessionId': current_sid}]
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        (folder / (current_sid + '.jsonl')).write_text(json.dumps(
            {'type': 'user', 'message': {'content': 'different conversation'}}) + '\n')
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                patch.object(chat.native, '_claude_run', return_value=json.dumps(rows).encode()):
            with self.assertRaisesRegex(ValueError, '정확한 원본 Claude 세션을 확인하지 못했습니다'):
                chat.handle({'action': 'read', 'source': source}, home=self.home)
            result = chat.handle({'action': 'read', 'source': {**source, 'sessionId': current_sid}}, home=self.home)
            self.assertEqual(result['messages'][0]['text'], 'different conversation')

    def test_claude_exact_background_read_maps_id_to_session_not_resume(self):
        source = {'agent': 'claude', 'home': '.claude', 'id': 'back1234'}
        sid = 'session-12345'
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        (folder / (sid + '.jsonl')).write_text(''.join(json.dumps(entry) + '\n' for entry in [
            {'type': 'user', 'message': {'content': 'fixture'}},
            {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': 123, 'content': '<pasted_content>queued</pasted_content>'}]))
        row = {'id': source['id'], 'sessionId': sid, 'kind': 'background',
               'state': 'idle', 'status': 'idle', 'cwd': str(self.cwd)}
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()) as run:
            read = chat.handle({'action': 'read', 'source': source}, home=self.home)
            combined = chat.handle({'action': 'read', 'source': source, 'requestId': self.request}, home=self.home)
            capabilities = chat.handle({'action': 'capabilities', 'source': source}, home=self.home)
            send = chat.handle({**self.args, 'source': source}, home=self.home)
        self.assertEqual(read['cwd'], str(self.cwd))
        self.assertEqual(read['messages'][0]['text'], 'fixture')
        self.assertEqual(read['queuedPrompts'], [{'ts': 123, 'text': 'queued'}])
        # The owning host never types into Claude; the board's own terminal does.
        self.assertFalse(read['capabilities']['canSend'])
        self.assertEqual(read['capabilities']['reason'], 'Claude 입력은 보드가 연결한 터미널로 전달합니다.')
        self.assertTrue(read['requiresNativeTerminal'])
        for key in ('canQueue', 'canSteer'):
            self.assertNotIn(key, read['capabilities'])
        for key in ('receipts', 'queue', 'queuedMessages', 'queueState'):
            self.assertNotIn(key, read)
            self.assertNotIn(key, combined)
        self.assertEqual(combined['messages'], read['messages'])
        self.assertEqual(capabilities['phase'], read['phase'])
        self.assertEqual(capabilities['kind'], 'background')
        self.assertNotIn('messages', capabilities)
        self.assertEqual(send['delivery'], 'rejected')
        self.assertFalse(send['canRetry'])
        self.assertEqual(send['requestId'], self.request)
        self.assertEqual(len(run.call_args_list), 4)
        self.assertTrue(all(call.args[1] == ['agents', '--json', '--all'] for call in run.call_args_list))

    def test_board_read_of_a_current_claude_row_takes_its_phase_without_claude_agents(self):
        sid = str(uuid.uuid4())
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        (folder / (sid + '.jsonl')).write_text(json.dumps(
            {'type': 'user', 'timestamp': '2026-10-11T01:00:00Z', 'message': {'content': 'fixture'}}) + '\n')
        # As the board lists it (collector.claude_row), from a host whose resident watch delivers.
        source = {'agent': 'claude', 'home': '.claude', 'id': 'back1234', 'sessionId': sid, 'kind': 'background',
                  'state': 'working', 'status': 'busy', 'phase': 'working', 'cwd': str(self.cwd)}
        read = {'action': 'read', 'source': source, 'liveRow': True}
        with patch.object(chat.native, '_claude_binary', side_effect=AssertionError('no claude lookup')), \
                patch.object(chat.native, '_claude_run', side_effect=AssertionError('no claude agents')):
            result = chat.handle(read, home=self.home)
            # With receipts asked along, as a client's read is.
            self.assertEqual(chat.handle({**read, 'requestId': self.request}, home=self.home)['phase'], 'working')
        self.assertEqual(result['messages'][0]['text'], 'fixture')
        self.assertEqual((result['phase'], result['kind'], result['cwd']), ('working', 'background', str(self.cwd)))
        self.assertEqual(result['workingSince'], collector.to_epoch('2026-10-11T01:00:00Z'))
        self.assertFalse(result['capabilities']['canSend'])
        # Anything else asks `claude agents` as before: a row not known current, another action,
        # a row without its state, a transcript not on this host.
        row = {'id': 'back1234', 'sessionId': sid, 'kind': 'background', 'state': 'idle', 'status': 'idle',
               'cwd': str(self.cwd)}
        missing = str(uuid.uuid4())
        for args in ({**read, 'liveRow': None}, {**read, 'action': 'capabilities'},
                     {**read, 'source': {key: value for key, value in source.items() if key not in ('state', 'status')}},
                     {**read, 'source': {**source, 'sessionId': missing}}):
            agents_row = {**row, 'sessionId': args['source']['sessionId']}
            with self.subTest(args=args), patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                    patch.object(chat.native, '_claude_run', return_value=json.dumps([agents_row]).encode()) as run:
                if args['source']['sessionId'] == missing:
                    with self.assertRaisesRegex(ValueError, '대화 기록'):
                        chat.handle(args, home=self.home)
                else:
                    self.assertEqual(chat.handle(args, home=self.home)['phase'], 'idle')
                self.assertEqual(run.call_count, 1)

    def test_native_read_times_answers_by_their_whole_turn_and_reports_the_running_turn_start(self):
        thread = self.thread('active')
        thread['turns'] = [
            {'id': 'done', 'status': 'completed', 'startedAt': 1000, 'completedAt': 1600, 'items': [
                {'type': 'userMessage', 'id': 'u1', 'content': [{'type': 'text', 'text': '질문'}]},
                {'type': 'agentMessage', 'id': 'a1', 'text': '중간 보고', 'phase': 'commentary'},
                {'type': 'commandExecution', 'id': 'c1', 'command': 'ls'},
                {'type': 'agentMessage', 'id': 'a2', 'text': '최종 답', 'phase': 'final_answer'}]},
            {'id': 'live', 'status': 'inProgress', 'startedAt': 2000, 'items': [
                {'type': 'userMessage', 'id': 'u2', 'content': [{'type': 'text', 'text': '다음 질문'}]},
                {'type': 'agentMessage', 'id': 'a3', 'text': '진행 중'}]}]
        result = self.handle(FakeClient(thread), {'action': 'read', 'source': self.source})
        self.assertEqual([(m['itemId'], m['ts']) for m in result['messages']],
                         [('u1', 1000), ('a1', None), ('c1', None), ('a2', 1600), ('u2', 2000), ('a3', None)])
        self.assertEqual(result['messages'][2]['toolKind'], 'command')
        # Marked as the list's reader marks them (collector.codex_messages): which answer is final.
        self.assertEqual([(m.get('messageId'), m.get('phase')) for m in result['messages'][1:4]],
                         [('a1', 'commentary'), ('c1', None), ('a2', 'final_answer')])
        self.assertEqual(result['workingSince'], 2000)
        thread['turns'] = thread['turns'][:1]
        thread['status'] = {'type': 'idle', 'activeFlags': []}
        self.assertNotIn('workingSince', self.handle(FakeClient(thread), {'action': 'read', 'source': self.source}))

    def test_working_claude_read_counts_from_the_newest_prompt_as_an_approximation(self):
        source = {'agent': 'claude', 'home': '.claude', 'id': 'back1234'}
        sid = 'session-12345'
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        lines = [{'type': 'user', 'timestamp': '2026-10-11T01:00:00Z', 'message': {'content': '시작해 주세요'}},
                 {'type': 'assistant', 'timestamp': '2026-10-11T01:05:00Z', 'message': {'content': [
                     {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'ls'}}]}},
                 {'type': 'user', 'timestamp': '2026-10-11T01:05:01Z', 'message': {'content': [
                     {'type': 'tool_result', 'content': 'ok'}]}}]
        (folder / (sid + '.jsonl')).write_text(''.join(json.dumps(line) + '\n' for line in lines))
        for state, expected in (('working', collector.to_epoch('2026-10-11T01:00:00Z')), ('idle', None)):
            row = {'id': source['id'], 'sessionId': sid, 'kind': 'background',
                   'state': state, 'status': 'busy' if state == 'working' else 'idle', 'cwd': str(self.cwd)}
            with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                    patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()):
                read = chat.handle({'action': 'read', 'source': source}, home=self.home)
            self.assertEqual(read.get('workingSince'), expected, state)
            self.assertEqual(read.get('workingSinceApprox'), True if expected else None)
            self.assertEqual([m['role'] for m in read['messages']], ['user', 'tool'])

    def test_claude_read_shows_80_questions_and_answers_past_tool_rows_and_large_results(self):
        source = {'agent': 'claude', 'home': '.claude', 'id': 'back1234'}
        sid = 'session-12345'
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        lines = []
        for number in range(100):
            lines += [{'type': 'user', 'message': {'content': '질문 %d' % number}},
                      {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '답변 %d' % number}] + [
                          {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'ls'}}] * 5}},
                      # A tool result as large as an image: 2 MB holds about 34 turns.
                      {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'x' * 60 * 1024}]}}]
        (folder / (sid + '.jsonl')).write_text(''.join(json.dumps(line) + '\n' for line in lines))
        row = {'id': source['id'], 'sessionId': sid, 'kind': 'background', 'state': 'idle', 'status': 'idle', 'cwd': str(self.cwd)}
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()):
            read = chat.handle({'action': 'read', 'source': source}, home=self.home)
        self.assertEqual(collector.conversation_count(read['messages']), collector.MESSAGE_LIMIT)
        self.assertEqual((len(read['messages']), read['messages'][0]['text']), (280, '질문 60'))
        self.assertIs(read['olderOmitted'], True)
        (folder / (sid + '.jsonl')).write_text(''.join(json.dumps(line) + '\n' for line in lines[:6]))
        with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()):
            read = chat.handle({'action': 'read', 'source': source}, home=self.home)
        self.assertEqual((len(read['messages']), read['olderOmitted']), (14, False))

    def test_claude_read_takes_model_and_effort_from_the_newest_main_response(self):
        source = {'agent': 'claude', 'home': '.claude', 'id': 'back1234'}
        sid = 'session-12345'
        folder = self.home / '.claude/projects/p'
        folder.mkdir(parents=True)
        row = {'id': source['id'], 'sessionId': sid, 'kind': 'background', 'state': 'idle', 'status': 'idle', 'cwd': str(self.cwd)}
        answer = lambda model, **fields: {'type': 'assistant', 'message': {'model': model, 'content': [{'type': 'text', 'text': 'ok'}]}, **fields}

        def read(lines):
            (folder / (sid + '.jsonl')).write_text(''.join(json.dumps(line) + '\n' for line in lines))
            with patch.object(chat.native, '_claude_binary', return_value='/fixture/claude'), \
                    patch.object(chat.native, '_claude_run', return_value=json.dumps([row]).encode()):
                return chat.handle({'action': 'read', 'source': source}, home=self.home)['modelSettings']

        # A subagent's response and a <synthetic> one come later but say nothing of the session.
        self.assertEqual(read([answer('claude-opus-5-5', effort='xhigh', perTurnEffort='xhigh'),
                               answer('claude-haiku-5-5', effort='low', isSidechain=True),
                               answer('<synthetic>', effort=None, perTurnEffort='max')]),
                         {'model': 'claude-opus-5-5', 'effort': 'xhigh', 'observed': 'last_response'})
        self.assertEqual(read([answer('claude-opus-5-5', perTurnEffort='max')])['effort'], 'max')
        # A model without effort levels records none: the older response's effort is not carried.
        self.assertEqual(read([answer('claude-opus-5-5', effort='high'), answer('claude-haiku-5-5', effort=None)]),
                         {'model': 'claude-haiku-5-5', 'effort': None, 'observed': 'last_response'})
        self.assertEqual(read([answer('claude-opus-5-5', effort='turbo')])['effort'], None)


class StoppedOnErrorTest(unittest.TestCase):
    def test_failed_receipt_explains_server_overload_without_exposing_native_error_text(self):
        request_id = 'request-overloaded-001'
        turn = {'id': 'failed-turn', 'status': 'failed',
                'items': [{'type': 'userMessage', 'clientId': request_id}],
                'error': {'codexErrorInfo': 'serverOverloaded', 'message': 'private Native diagnostic'}}
        result = chat._receipt({'agent': 'codex'}, request_id, {'turns': [turn]})
        self.assertEqual(result['delivery'], 'failed')
        self.assertTrue(result['confirmed'])
        self.assertFalse(result['canRetry'])
        self.assertEqual(result['failureCode'], 'server_overloaded')
        self.assertNotIn('private', json.dumps(result))
        turn['error']['codexErrorInfo'] = 'private-arbitrary-code'
        self.assertNotIn('failureCode', chat._receipt({'agent': 'codex'}, request_id, {'turns': [turn]}))
        turn['error'] = 'private invalid Native error'
        self.assertNotIn('failureCode', chat._receipt({'agent': 'codex'}, request_id, {'turns': [turn]}))

    def test_a_codex_stopped_on_an_error_reads_as_waiting_and_says_why_input_is_locked(self):
        source = {'agent': 'codex', 'home': '.codex-isolated', 'id': str(uuid.uuid4()), 'cwd': '/tmp/project'}
        thread = {'id': source['id'], 'cwd': '/tmp/project', 'status': {'type': 'systemError'}, 'canAcceptDirectInput': True,
                  'source': 'cli', 'updatedAt': 1, 'turns': [{'id': 't-1', 'status': 'failed', 'items': []}]}
        with patch.object(chat, '_client', return_value=FakeClient(thread)):
            result = chat.handle({'action': 'read', 'source': source})
        self.assertEqual(result['phase'], 'needs_input', 'as the list says (답 필요)')
        self.assertFalse(result['capabilities']['canSend'])
        self.assertIn('오류로 멈췄습니다', result['capabilities']['reason'])


class RecentHistoryTests(unittest.TestCase):
    """A conversation read pages the latest history instead of loading the whole rollout."""
    def setUp(self):
        self.source = {'agent': 'codex', 'home': '.codex-isolated', 'id': str(uuid.uuid4()), 'cwd': '/tmp/project'}

    def thread(self, turns, kind='idle'):
        return {'id': self.source['id'], 'cwd': self.source['cwd'], 'turns': turns,
                'status': {'type': kind, 'activeFlags': []}, 'canAcceptDirectInput': True,
                'source': 'cli', 'updatedAt': 1}

    @staticmethod
    def turn(number, tools, status='completed'):
        items = [{'type': 'userMessage', 'id': 'u%d' % number, 'clientId': 'request-%04d' % number,
                  'content': [{'type': 'text', 'text': 'ask %d' % number}]}]
        items += [{'type': 'commandExecution', 'id': 'c%d-%d' % (number, index), 'command': 'ls'} for index in range(tools)]
        items.append({'type': 'agentMessage', 'id': 'a%d' % number, 'text': 'answer %d' % number})
        return {'id': 'turn-%d' % number, 'status': status, 'startedAt': number, 'completedAt': number, 'items': items}

    def read(self, client, **args):
        with patch.object(chat, '_client', return_value=client):
            return chat.handle({'action': 'read', 'source': self.source, **args})

    def test_long_conversation_reads_only_its_latest_turns(self):
        client = FakeClient(self.thread([self.turn(number, 30) for number in range(1, 41)]))
        result = self.read(client, requestId='request-0040')
        self.assertNotIn(True, [params.get('includeTurns') for method, params in client.calls if method == 'thread/read'])
        self.assertEqual(len(result['messages']), collector.ROW_LIMIT)
        self.assertEqual(result['messages'][-1]['text'], 'answer 40')
        self.assertEqual(result['receipts'][0]['delivery'], 'completed')
        # 32 rows per turn: the 400th newest row is in turn 28, whose user message is on page five.
        self.assertEqual(len([m for m, _ in client.calls if m == 'thread/items/list']), 5)
        self.assertEqual([turn['id'] for turn in result['turns']], ['turn-%d' % number for number in range(25, 41)])
        self.assertEqual((result['messages'][0]['role'], result['messages'][0]['turnId']), ('tool', 'turn-28'))
        self.assertIs(result['olderOmitted'], True)

    def test_paging_counts_questions_and_answers_not_rows(self):
        # 5 rows a turn: 80 rows fill page one, 80 questions and answers take two pages.
        client = FakeClient(self.thread([self.turn(number, 3) for number in range(1, 61)]))
        result = self.read(client)
        self.assertEqual(len([m for m, _ in client.calls if m == 'thread/items/list']), 2)
        self.assertEqual(collector.conversation_count(result['messages']), collector.MESSAGE_LIMIT)
        self.assertEqual((len(result['messages']), result['messages'][0]['text']), (200, 'ask 21'))
        self.assertIs(result['olderOmitted'], True, 'older items were left unread')
        # A thread read to its start leaves nothing out.
        client = FakeClient(self.thread([self.turn(number, 3) for number in range(1, 4)]))
        result = self.read(client)
        self.assertEqual((len(result['messages']), result['olderOmitted']), (15, False))
        self.assertEqual(collector.codex_window_edge([{'item': {'type': 'agentMessage', 'text': ' '}, 'turnId': 't'}] * 500), None)

    def test_kept_turn_reaches_back_to_its_user_message(self):
        # One turn longer than a page: its request is still found, its start time kept.
        client = FakeClient(self.thread([self.turn(1, 5), self.turn(2, 250)]))
        result = self.read(client, requestId='request-0002')
        self.assertEqual(result['receipts'][0]['delivery'], 'completed')
        self.assertEqual([turn['id'] for turn in result['turns']], ['turn-1', 'turn-2'])

    def test_just_started_turn_without_items_is_the_active_one(self):
        started = {'id': 'turn-3', 'status': 'inProgress', 'startedAt': 3, 'items': []}
        client = FakeClient(self.thread([self.turn(1, 1), self.turn(2, 1), started], kind='active'))
        result = self.read(client)
        self.assertEqual(result['phase'], 'working')
        self.assertEqual(result['activeTurnId'], 'turn-3')
        self.assertEqual(result['messages'][-1]['text'], 'answer 2')

    def test_turns_past_a_slow_items_read_show_by_their_summaries(self):
        # Image work makes item pages slow: past its budget the read stops after one page, and
        # the turns before it come as summaries (question and final answer) up to 80 of them.
        client = FakeClient(self.thread([self.turn(number, 20) for number in range(1, 61)]))
        with patch.object(collector, 'HISTORY_ITEMS_BUDGET', -1, create=True):
            result = self.read(client)
        self.assertEqual(len([m for m, _ in client.calls if m == 'thread/items/list']), 1)
        self.assertEqual(collector.conversation_count(result['messages']), collector.MESSAGE_LIMIT)
        self.assertEqual(result['messages'][0]['text'], 'ask 21')
        self.assertEqual(result['messages'][-1]['text'], 'answer 60')
        # 22 items a turn: page one holds turns 57-60 and the last 12 of turn 56, whose
        # question comes from its summary. Turns 21-55 show no tool records.
        tools = set(row['turnId'] for row in result['messages'] if row['role'] == 'tool')
        self.assertEqual(tools, {'turn-%d' % number for number in range(56, 61)})
        self.assertIn('ask 56', [row['text'] for row in result['messages']])
        self.assertEqual(result['turns'][0]['id'], 'turn-21')
        self.assertIs(result['olderOmitted'], True)

    def test_summaries_reaching_the_start_leave_nothing_out(self):
        client = FakeClient(self.thread([self.turn(number, 20) for number in range(1, 31)]))
        with patch.object(collector, 'HISTORY_ITEMS_BUDGET', -1, create=True):
            result = self.read(client)
        self.assertEqual(len([m for m, _ in client.calls if m == 'thread/items/list']), 1)
        self.assertEqual(collector.conversation_count(result['messages']), 60)
        self.assertEqual(result['messages'][0]['text'], 'ask 1')
        self.assertIs(result['olderOmitted'], False)

    def test_history_pages_are_bounded(self):
        client = FakeClient(self.thread([self.turn(1, 5000)]))
        result = self.read(client)
        self.assertEqual(len([m for m, _ in client.calls if m == 'thread/items/list']), collector.HISTORY_PAGES)
        self.assertEqual(len(result['messages']), collector.ROW_LIMIT)
        self.assertIs(result['olderOmitted'], True)

    def test_daemon_without_paged_history_is_read_whole(self):
        unknown = chat.NativeRejected({'code': -32600, 'message': 'Invalid request: unknown variant `thread/items/list`, '
                                                                  'expected one of `thread/attachment/add`'})
        self.assertEqual((unknown.category, unknown.unknown_variant), ('unknownVariant', 'thread/items/list'))
        thread = self.thread([self.turn(1, 1)])
        client = FakeClient(thread, outcomes={'thread/items/list': unknown})
        result = self.read(client)
        self.assertEqual([(m, p.get('includeTurns')) for m, p in client.calls],
                         [('thread/read', False), ('thread/items/list', None), ('thread/read', True)])
        self.assertEqual(result['messages'][-1]['text'], 'answer 1')
        for other in (chat.NativeRejected({'code': -32603, 'message': 'internal error'}),
                      # A rejected parameter value names its variant too; that is not an older daemon.
                      chat.NativeRejected({'code': -32600, 'message': 'Invalid request: unknown variant `notloaded`, expected one of `summary`'}),
                      chat.NativeRejected({'code': -32600, 'message': 'Invalid request: unknown variant `thread/items/list`'})):
            with self.subTest(error=other.unknown_variant), self.assertRaises(chat.NativeRejected):
                self.read(FakeClient(thread, outcomes={'thread/turns/list': other}))

    def test_thread_in_the_legacy_format_is_read_whole(self):
        # codex app-server: ThreadStoreError::Unsupported -> method_not_found("... is not supported yet").
        thread = self.thread([self.turn(1, 1)])
        for method in ('thread/items/list', 'thread/turns/list'):
            with self.subTest(method=method):
                legacy = chat.NativeRejected({'code': -32601, 'message': method + ' is not supported yet'})
                client = FakeClient(thread, outcomes={method: legacy})
                result = self.read(client)
                self.assertEqual([(m, p.get('includeTurns')) for m, p in client.calls if m == 'thread/read'],
                                 [('thread/read', False), ('thread/read', True)])
                self.assertEqual(result['messages'][-1]['text'], 'answer 1')
        self.assertTrue(collector.paging_unsupported(collector.RpcReplyError('thread/items/list is not supported yet', -32601), 'thread/items/list'))

    def test_collector_fallback_names_an_older_daemon(self):
        older = collector.RpcReplyError('Invalid request: unknown variant `thread/items/list`, expected one of `x`', -32600)
        self.assertTrue(collector.paging_unsupported(older, 'thread/items/list'))
        self.assertFalse(collector.paging_unsupported(older, 'thread/turns/list'))
        self.assertFalse(collector.paging_unsupported(collector.RpcReplyError('Invalid request: unknown variant `notLoaded`', -32600), 'thread/turns/list'))
        self.assertFalse(collector.paging_unsupported(collector.RpcReplyError('Invalid request: missing field', -32600), 'thread/items/list'))
        self.assertFalse(collector.paging_unsupported(collector.RpcReplyError('unknown variant `thread/items/list`', -32603), 'thread/items/list'))


if __name__ == '__main__':
    unittest.main()
