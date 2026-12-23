"""A session stopped by a usage limit that another one carries on: which window may end, and the link kept."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import session_handover as sh
from goals import GoalError
import test_session_labels

RULE = '─' * 60
SID = '0b9c7a52-6f0e-4a55-9a0f-3f1f0c1d2e3f'
SAID = '❯ example line\n  ⎿  You\'ve hit your Fable limit · resets Dec 28 at 1:27am\n'
MENU = SAID + '▔' * 60 + '''
  What do you want to do?

  ❯ 1. Stop and wait for limit to reset
    2. Wait here, then continue automatically at Dec 28 at 1:27am
    3. Upgrade your plan

  enter to confirm · esc to cancel
'''


def box(typed='', above=SAID, below='  ⏵⏵ auto mode on (shift+tab to cycle)'):
    return '\n'.join((above, RULE, '\x1b[0m❯ ' + typed + '\x1b[0m', RULE, below, ''))


AUTO = box(below='  ⚠ Usage limit reached · limit resets 7:46am\n    Continuing automatically at 7:46am · esc to cancel')
OTHER = '\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n'
CODEX = "■ You've hit your usage limit.\n\n\n\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n  gpt-test · ~/work\n"


class Terminals:
    def __init__(self, *screens, key='new-session:x', agent='claude', **row):
        self.screens, self.keys, self.ended = list(screens), [], []
        native = {'host': 'mac', 'agent': agent, 'id': SID, **({'sessionId': SID} if agent == 'claude' else {'home': '.codex'})}
        self.rows = [{'id': 'a' * 32, 'key': key, 'alive': True, 'closed': False, 'host': 'mac', 'nativeSource': native, **row}]

    def list(self):
        return self.rows

    def capture(self, _id, styled=False, touch=True):
        assert styled and not touch
        screen = self.screens[0] if len(self.screens) == 1 else self.screens.pop(0)
        if isinstance(screen, Exception):
            raise screen
        return screen

    def send_keys(self, _id, keys):
        self.keys += keys

    def release_handed(self, identifier):
        self.ended.append(identifier)
        return {**self.rows[0], 'closed': True}


def release(terms, agent='claude'):
    noted = []
    flow = SimpleNamespace(remember_recovery=lambda row: noted.append('kept'), end_hold=lambda row: None,
                           note_release=lambda row, why: noted.append(why))
    source = {'host': 'mac', 'agent': agent, 'id': SID, **({'sessionId': SID} if agent == 'claude' else {})}
    return sh.release(SimpleNamespace(terminals=terms, workflow=flow), source, sleep=lambda _s: None), noted


class ReleaseTest(unittest.TestCase):
    def test_the_limit_menu_is_left_with_escape_and_never_answered(self):
        terms = Terminals(MENU, box())
        self.assertEqual(release(terms), ({'released': 1, 'kept': None}, ['kept', 'handover']))
        self.assertEqual((terms.keys, terms.ended), (['Escape'], ['a' * 32]))

    def test_a_session_set_to_continue_by_itself_ends_too(self):
        terms = Terminals(AUTO)
        self.assertEqual(release(terms)[0], {'released': 1, 'kept': None})
        self.assertEqual(terms.keys, [])

    def test_a_draft_a_running_turn_another_question_or_an_unknown_screen_stays(self):
        for screens, why in (([box('아직 안 보낸 글')], 'draft'), ([MENU, box('아직 안 보낸 글')], 'draft'), ([MENU], 'menu'),
                             ([OTHER], 'menu'), ([box(above='✻ Working… (12s · esc to interrupt)')], 'working'),
                             (['무슨 화면인지 모름'], 'unknown'), ([RuntimeError('화면')], 'unknown')):
            terms = Terminals(*screens)
            self.assertEqual(release(terms)[0], {'released': 0, 'kept': why}, why)
            self.assertEqual(terms.ended, [])
            if screens == [OTHER]:
                self.assertEqual(terms.keys, [])

    def test_codex_at_its_empty_prompt_ends_and_one_with_a_draft_stays(self):
        self.assertEqual(release(Terminals(CODEX, agent='codex'), 'codex')[0], {'released': 1, 'kept': None})
        typed = CODEX.replace('\x1b[2mAsk Codex to do anything', '아직 안 보낸 글')
        self.assertEqual(release(Terminals(typed, agent='codex'), 'codex')[0], {'released': 0, 'kept': 'draft'})

    def test_other_sessions_estimated_links_and_bots_are_never_ended(self):
        for changed in ({'closed': True}, {'alive': False}, {'linkConfidence': 'estimated'},
                        {'nativeSource': {'host': 'mac', 'agent': 'claude', 'id': 'other-session', 'sessionId': 'other-session'}}):
            terms = Terminals(box(), **changed)
            self.assertEqual(release(terms)[0], {'released': 0, 'kept': None}, changed)
            self.assertEqual(terms.ended, [])
        terms = Terminals(box(), key='gideon:x')
        with self.assertRaises(ValueError):
            release(terms)
        self.assertEqual(terms.ended, [])


class StoreTest(unittest.TestCase):
    def test_the_link_is_private_kept_and_shown_on_the_row(self):
        with tempfile.TemporaryDirectory() as temp:
            store = sh.SessionHandover(temp)
            old = {'host': 'mac', 'agent': 'claude', 'id': SID, 'home': '.claude', 'sessionId': SID}
            new = {'host': 'mac', 'agent': 'codex', 'id': str(uuid.uuid4()), 'home': '.codex'}
            rows = {'hosts': [{'name': 'mac', 'data': {'claude': [{**old, 'agent': 'claude'}], 'codex': []}}]}
            self.assertEqual(store.decorate(rows)['sessionHandover'], {'ok': True})
            store.link(old, new, 5)
            shown = sh.SessionHandover(temp).decorate(rows)
            self.assertEqual(shown['hosts'][0]['data']['claude'][0]['handedTo'], {'source': new, 'at': 5})
            self.assertEqual(os.stat(Path(temp) / 'session-handover.json').st_mode & 0o777, 0o600)
            with self.assertRaises(GoalError):
                store.link(old, old)
            (Path(temp) / 'session-handover.json').write_text(json.dumps({'version': 2}))
            self.assertFalse(sh.SessionHandover(temp).decorate(rows)['sessionHandover']['ok'])


class RouteTest(unittest.TestCase):
    setUp = test_session_labels.SessionLabelsHTTPTest.setUp
    tearDown = test_session_labels.SessionLabelsHTTPTest.tearDown
    request = test_session_labels.SessionLabelsHTTPTest.request

    def test_only_a_listed_session_with_an_exact_action(self):
        path, other = '/api/session-handover', {**self.source, 'id': str(uuid.uuid4())}
        self.board.state[self.host['name']]['data']['codex'].append({**self.native, 'id': other['id']})
        link = {'source': self.source, 'action': 'link', 'target': other}
        self.assertEqual(self.request('POST', path, link, auth=False)[0].status, 401)
        self.assertEqual(self.request('POST', path, link, csrf=False)[0].status, 403)
        for bad in ({**link, 'action': 'pay'}, {**link, 'action': 'release'}, {**link, 'target': {**other, 'id': str(uuid.uuid4())}},
                    {'source': self.source, 'action': 'link'}):
            self.assertEqual(self.request('POST', path, bad)[0].status, 400, bad)
        self.assertEqual(self.request('POST', path, link)[0].status, 200)
        rows = self.request('GET', '/api/snapshot')[1]['hosts'][0]['data']['codex']
        self.assertEqual([row.get('handedTo', {}).get('source') for row in rows], [other, None])


if __name__ == '__main__':
    unittest.main()
