"""A conversation stopped by a usage limit that another account carries on.

A program that opened the follow-up session (it decides when and where) asks the board for two
things. `release` ends the stopped session's own window, so the session cannot start the same
instruction again by itself once its limit resets; the conversation stays and can be opened again.
A window that holds an unsent draft, still works, or shows a question this module does not know is
left as it is. `SessionHandover` remembers where the conversation went, for one line on its screen.
"""
import copy
import json
import os
import re
import sys
import time

from goals import GoalError, Goals, MAX_BYTES
from session_labels import _KeptRead, _identity, _key, _lstat_key, _row_key
import settings

LIMIT = 500
SETTLE_SECONDS = 0.6
# Claude Code's own menu at a reached limit. Only its "wait" row proves which menu it is;
# Escape leaves it without choosing any row, so a paid row is never pressed.
LIMIT_MENU = re.compile(r'^(?:stop and wait|wait here)\b.*(?:limit|continue)', re.I)
RUNNING = re.compile(r'esc to interrupt', re.I)


class SessionHandover(_KeptRead, Goals):
    """Which session carries a stopped conversation on. Rows carry it as `handedTo`."""

    def __init__(self, state_dir):
        super().__init__(state_dir)
        self.path = self.directory / 'session-handover.json'
        self.lock_path = self.directory / 'session-handover.lock'

    @staticmethod
    def _unavailable():
        return GoalError('이어서 하는 세션 기록을 안전하게 읽거나 저장하지 못했습니다.', 'session_handover_unavailable', 503)

    def _read(self):
        settings.safe_path(self.path, private=True, allow_missing=True)
        try:
            fd = os.open(str(self.path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {'version': 1, 'rows': {}}
        try:
            with os.fdopen(fd, 'rb') as stream:
                if self._private_file(stream.fileno()).st_size > MAX_BYTES:
                    raise ValueError('file size')
                data = json.loads(stream.read(MAX_BYTES + 1))
            if (not isinstance(data, dict) or set(data) != {'version', 'rows'} or data['version'] != 1
                    or not isinstance(data['rows'], dict) or len(data['rows']) > LIMIT):
                raise ValueError('store')
            for key, row in data['rows'].items():
                if (not isinstance(row, dict) or set(row) != {'source', 'target', 'at'} or type(row['at']) is not int
                        or _identity(row['source']) != row['source'] or _key(row['source']) != key
                        or _identity(row['target']) != row['target']):
                    raise ValueError('row')
            return data
        except (GoalError, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
            raise self._unavailable() from None

    def link(self, source, target, at=None):
        source, target = _identity(source), _identity(target)
        if source == target:
            raise GoalError('같은 세션으로는 이어 붙일 수 없습니다.', 'invalid_session_handover')
        key = _key(source)
        with self._storage(write=True):
            data = self._read()
            data['rows'].pop(key, None)
            while len(data['rows']) >= LIMIT:  # The newest is the last one; a full store forgets its oldest.
                del data['rows'][next(iter(data['rows']))]
            data['rows'][key] = {'source': source, 'target': target, 'at': int(time.time() if at is None else at)}
            self._write(data)
            return copy.deepcopy(data['rows'][key])

    def decorate(self, snapshot, in_place=False):
        if not in_place:
            snapshot = copy.deepcopy(snapshot)
        try:
            with self._storage():
                rows = (self._read_cached() or {})['rows'] if _lstat_key(self.path) is not None else {}
        except GoalError as exc:
            return {**snapshot, 'sessionHandover': {'ok': False, **exc.payload}}
        for host in snapshot.get('hosts', []) if rows else []:
            for agent in ('codex', 'claude'):
                for row in (host.get('data') or {}).get(agent, []):
                    found = rows.get(_row_key({**row, 'host': host['name'], 'agent': agent}))
                    if found:
                        row['handedTo'] = {'source': dict(found['target']), 'at': found['at']}
        return {**snapshot, 'sessionHandover': {'ok': True}}


def _names(source):
    return (source.get('host'), source.get('agent'), source.get('sessionId') or source.get('id'))


def windows(terminals, source):
    """Live board terminals running this very conversation (an estimated link is not one)."""
    return [row for row in terminals.list() if row.get('alive') and not row.get('closed')
            and isinstance(row.get('nativeSource'), dict) and row.get('linkConfidence') != 'estimated'
            and _names(row['nativeSource']) == _names(source)]


def kept_reason(terminals, terminal_id, claude, sleep=time.sleep):
    """Why this window must stay (draft, working, menu, unknown), or None when it may end."""
    from chat import SGR, claude_draft_absent, input_ready, parse_menu, screen_at_rest

    screen = terminals.capture(terminal_id, styled=True, touch=False)
    menu = parse_menu(SGR.sub('', screen))
    if menu is not None:
        if not claude or not any(LIMIT_MENU.match(option['label']) for option in menu['options']):
            return 'menu'
        terminals.send_keys(terminal_id, ['Escape'])
        sleep(SETTLE_SECONDS)
        screen = terminals.capture(terminal_id, styled=True, touch=False)
    plain = SGR.sub('', screen)
    if RUNNING.search('\n'.join([line for line in plain.split('\n') if line.strip()][-14:])):
        return 'working'
    if parse_menu(plain) is not None:
        return 'menu'
    if claude_draft_absent(screen) if claude else screen_at_rest(screen):
        return None
    return 'draft' if not claude or input_ready(plain) else 'unknown'


def release(server, source, sleep=time.sleep):
    """End the windows of a session another one carries on. {'released', 'kept'}: how many ended,
    and why one did not (None when none is left)."""
    from terminal import BOT_KEY

    terminals, workflow = server.terminals, server.workflow
    released, kept = 0, None
    for row in windows(terminals, source):
        if str(row.get('key') or '').startswith(BOT_KEY):
            raise ValueError('봇이 관리하는 세션은 닫지 않습니다.')
        claude = row['nativeSource'].get('agent') == 'claude'
        try:
            reason = kept_reason(terminals, row['id'], claude, sleep)
        except (RuntimeError, OSError, ValueError, KeyError):
            reason = 'unknown'
        ended = terminals.release_handed(row['id']) if reason is None else None
        if ended is None:
            kept = kept or reason or 'unknown'
            continue
        released += 1
        store = getattr(server, 'session_auto_closed', None)
        try:
            if claude and store is not None:
                store.mark(row['nativeSource'], int(time.time()))  # Findable in the first list.
        except (GoalError, ValueError, RuntimeError, OSError):
            pass
        workflow.remember_recovery(ended)
        workflow.end_hold(ended)
        workflow.note_release(row, 'handover')
        sys.stderr.write('다른 계정에서 이어 하는 세션의 이전 터미널을 닫았습니다: %s\n' % row.get('host'))
    return {'released': released, 'kept': kept}
