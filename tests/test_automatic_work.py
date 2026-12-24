import copy
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from automatic_work import AutomaticWork
from goals import GoalError


def source(identifier='session-a', **extra):
    return {'host': 'mini', 'agent': 'codex', 'home': '.codex-example', 'id': identifier, **extra}


def row(identifier='session-a', **extra):
    return {**source(identifier), 'title': '목록의 작업', 'phase': 'working', 'project': '예제', **extra}


def snapshot(*rows, ok=True, host='mini'):
    return {'hosts': [{'name': host, 'ok': ok, 'data': {
        agent: [r for r in rows if r['agent'] == agent] for agent in ('codex', 'claude')}}]}


def msg(role, text, identifier, **extra):
    return {'role': role, 'text': text, 'id': identifier, **extra}


class AutomaticWorkTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        os.chmod(self.directory, 0o700)
        self.store = AutomaticWork(self.directory)

    def tearDown(self):
        self.temporary.cleanup()

    def active(self, result=None):
        return [goal for goal in (result or self.store.snapshot())['goals']
                if not goal['automation'].get('mergedInto')]

    def goal(self):
        return self.active()[0]

    def assert_error(self, code, fn):
        with self.assertRaises(GoalError) as error:
            fn()
        self.assertEqual(error.exception.payload['code'], code)

    def test_immediate_tasks_without_registration_or_conversation(self):
        got = self.store.sync(snapshot(row(), row('session-b')))
        self.assertEqual(len(self.active(got)), 2)
        self.assertEqual(self.goal()['title'], '목록의 작업')
        self.assertEqual(self.goal()['status'], 'in_progress')
        self.assertEqual(self.goal()['activity'], 'active')
        self.assertTrue(self.goal()['automatic'])
        self.assertEqual(self.goal()['next'], '')

    def test_stable_identity_and_repeated_snapshot_does_not_write(self):
        self.store.sync(snapshot(row()))
        prior = self.store.snapshot()
        with patch.object(self.store, '_write', side_effect=AssertionError('duplicate write')):
            self.assertEqual(self.store.sync(snapshot(row())), prior)
        another = AutomaticWork(self.directory)
        self.assertEqual(another.sync(snapshot(row())), prior)

    def test_exact_host_agent_home_identity_keeps_four_tasks(self):
        self.store.sync([row(), row(home='.codex-other'), row(host='air'), row(agent='claude', home='.claude')])
        self.assertEqual(len(self.active()), 4)

    def test_same_project_and_title_never_merge(self):
        self.store.sync(snapshot(row(), row('session-b', cwd='/same/project')))
        self.assertEqual(len(self.active()), 2)

    def test_worker_parents_merge_only_same_scope_even_out_of_order(self):
        self.store.sync([row('child', parentSessionId='parent'), row('parent'),
                         row('elsewhere', parentSessionId='parent', home='.codex-other')])
        active = self.active()
        self.assertEqual(len(active), 2)
        joined = next(g for g in active if len(g['sessions']) == 2)
        self.assertEqual({r['id'] for r in joined['sessions']}, {'child', 'parent'})
        self.assertEqual(joined['automation']['relation']['kind'], 'parent_session')
        before = self.store.snapshot()
        self.assertEqual(self.store.sync([row('child', parentSessionId='parent'), row('parent'),
                                        row('elsewhere', parentSessionId='parent', home='.codex-other')]), before)

    def test_parent_chain_and_cycle(self):
        self.store.sync([row('grandchild', parentSessionId='child'), row('child', parentSessionId='parent'), row('parent')])
        self.assertEqual(len(self.active()), 1)
        self.assertEqual(len(self.goal()['sessions']), 3)
        separate = AutomaticWork(self.directory / 'separate')
        separate.sync([row('cycle-a', parentSessionId='cycle-b'), row('cycle-b', parentSessionId='cycle-a')])
        self.assertEqual(len([g for g in separate.snapshot()['goals'] if not g['archived']]), 2)

    def test_confirmed_handoff_cross_host_is_explicit_and_idempotent(self):
        self.store.sync([row()])
        target = source('destination', host='air', home='.codex-other')
        self.assertEqual(self.store.link_sessions(source(), target), 1)
        self.assertEqual(len(self.goal()['sessions']), 2)
        before = self.store.snapshot()
        self.assertEqual(self.store.link_sessions(source(), target), 0)
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(self.store.link_sessions(source('missing'), target), 0)

    def test_offline_host_with_no_cached_rows_marks_prior_tasks_offline(self):
        self.store.sync(snapshot(row()))
        self.store.sync({'hosts': [{'name': 'mini', 'ok': False, 'data': None}]})
        self.assertEqual(self.goal()['connection']['state'], 'offline')
        self.assertEqual(self.goal()['status'], 'in_progress')

    def test_corrupt_or_insecure_storage_is_preserved(self):
        self.store.path.write_text('{broken')
        self.store.path.chmod(0o600)
        before = self.store.path.read_bytes()
        self.assert_error('automatic_work_unavailable', lambda: self.store.sync(snapshot(row())))
        self.assertEqual(self.store.path.read_bytes(), before)
        self.store.path.unlink()
        self.store.sync(snapshot(row()))
        self.store.path.chmod(0o644)
        self.assert_error('automatic_work_unavailable', self.store.snapshot)

    def test_structurally_corrupt_record_is_not_replaced(self):
        self.store.sync(snapshot(row()))
        data = json.loads(self.store.path.read_text())
        data['goals'][0]['createdAt'] = None
        self.store.path.write_text(json.dumps(data))
        before = self.store.path.read_bytes()
        self.assert_error('automatic_work_unavailable', lambda: self.store.sync(snapshot(row())))
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_symlink_or_shared_lock_does_not_modify_other_files(self):
        victim = self.directory / 'external-record'
        victim.write_text('unchanged')
        victim.chmod(0o600)
        self.store.path.symlink_to(victim)
        self.assert_error('automatic_work_unavailable', self.store.snapshot)
        self.assertEqual(victim.read_text(), 'unchanged')
        self.store.path.unlink()
        self.store.lock_path.unlink(missing_ok=True)
        os.link(victim, self.store.lock_path)
        self.assert_error('automatic_work_unavailable', self.store.snapshot)
        self.assertEqual(victim.read_text(), 'unchanged')

    def test_atomic_failed_save_keeps_old_file(self):
        self.store.sync(snapshot(row()))
        before = self.store.path.read_bytes()
        with patch('automatic_work.os.replace', side_effect=OSError('fixture failure')):
            self.assert_error('automatic_work_unavailable', lambda: self.store.sync(snapshot(row(), row('second'))))
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(list(self.directory.glob('.automatic-work-*.tmp')), [])

    def test_two_instances_do_not_lose_independent_sessions(self):
        stores = [AutomaticWork(self.directory), AutomaticWork(self.directory)]
        errors = []
        def add(index):
            try:
                for n in range(5):
                    stores[index].sync([row('session-%s-%s' % (index, n))])
            except Exception as error:
                errors.append(error)
        threads = [threading.Thread(target=add, args=(index,)) for index in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.active()), 10)

    def test_external_claude_interactive_uses_valid_native_session_id(self):
        native = row('', agent='claude', home=None, kind='interactive', sessionId='019aaaaa-0000-7000-8000-000000000003')
        before = copy.deepcopy(native)
        self.store.sync([native, row('', agent='claude', kind='interactive', sessionId='../bad'),
                         row('', agent='claude', kind='background', sessionId='019aaaaa-0000-7000-8000-000000000004')])
        self.assertEqual(len(self.active()), 1)
        self.assertEqual(self.goal()['sessions'][0]['id'], native['sessionId'])
        self.assertEqual(native, before)

    def test_malformed_rows_are_skipped_without_guessing_identity(self):
        self.store.sync([{'host': 'mini', 'agent': 'codex'}, row(home='../bad'), row()])
        self.assertEqual(len(self.active()), 1)


if __name__ == '__main__':
    unittest.main()
