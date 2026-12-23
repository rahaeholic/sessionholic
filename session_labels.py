"""Private board display names and read marks. Native titles and session identities never change."""
import copy
from contextlib import contextmanager
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata

from goals import GoalError, Goals, MAX_BYTES, _sessions
from launch import scrub_text
import settings

TITLE_LIMIT = 160
MAX_LABELS = 2000


def reference(source):
    if not isinstance(source, dict) or source.get('agent') not in ('codex', 'claude'):
        raise GoalError('제목을 바꿀 세션을 다시 선택해 주세요.', 'invalid_session_label')
    value = {key: source.get(key) for key in ('host', 'agent', 'id', 'home')}
    if not value['id'] and value['agent'] == 'claude' and source.get('kind') == 'interactive':
        value['id'] = source.get('sessionId')
    result = _sessions([value])[0]
    result.pop('point')
    return result


def _identity(source):
    identity = reference(source)
    # A native Claude worker id and its transcript UUID can differ. A reused
    # worker id must never inherit another transcript's display name.
    if identity['agent'] == 'claude' and source.get('sessionId'):
        sid = source['sessionId']
        if not isinstance(sid, str) or not re.fullmatch(r'[0-9A-Za-z-]{8,64}', sid):
            raise ValueError('세션의 대화 식별자를 확인해 주세요.')
        identity['sessionId'] = sid
    return identity


def _key(identity):
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# Every store identifies every listed row on every snapshot (six times a row): a row's key
# is kept by the fields _identity reads. Bounded; emptied when full.
_ROW_KEYS = {}
_ROW_KEYS_LIMIT = 8192


def _row_key(source):
    """_key(_identity(source)) of a listed row, or None when it cannot be identified."""
    try:
        memo = (source.get('host'), source.get('agent'), source.get('id'),
                source.get('home'), source.get('kind'), source.get('sessionId'))
        found = _ROW_KEYS.get(memo, False)
    except TypeError:
        # A field that cannot be a dictionary key: identified without the memo.
        memo, found = None, False
    if found is False:
        try:
            found = _key(_identity(source))
        except (GoalError, ValueError):
            found = None
        if memo is not None:
            if len(_ROW_KEYS) >= _ROW_KEYS_LIMIT:
                _ROW_KEYS.clear()
            _ROW_KEYS[memo] = found
    return found


def _lstat_key(path):
    """What changes when a store file is replaced (every write is a new file), rewritten in
    place, or has its owner, mode or links changed; None when it is missing or unreadable."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _title(value):
    if value is None:
        return None
    if (not isinstance(value, str) or len(value) > TITLE_LIMIT
            or any(unicodedata.category(char) in ('Cc', 'Cs') or '\u202a' <= char <= '\u202e'
                   or '\u2066' <= char <= '\u2069' for char in value)):
        raise GoalError('보드 표시 제목은 제어문자 없이 160자 이내로 입력해 주세요.', 'invalid_session_label')
    return scrub_text(value.strip()) or None


class _KeptRead:
    """A display store's parsed file, kept for decorate (which only looks) while the file is
    the same, so the list's poll does not parse and check an unchanged file again."""
    def state_key(self):
        """Changes whenever what decorate reads could have: the store file and its lock file."""
        return _lstat_key(self.path), _lstat_key(self.lock_path)

    def _read_cached(self):
        """_read, kept while _lstat_key of the file stays the same; the caller holds _storage.
        The key is taken before reading: a file replaced meanwhile is read again next time.
        Writers change what _read returns before writing it, so they never get this one."""
        key = _lstat_key(self.path)
        kept = getattr(self, '_kept', None)
        if key is not None and kept is not None and kept[0] == key:
            return kept[1]
        data = self._read()
        self._kept = (key, data) if key is not None and data is not None else None
        return data


class SessionLabels(_KeptRead, Goals):
    """Reuse the existing private-file, flock and atomic-write contract only.

    No goal, native process, conversation, SSH or external service is consulted.
    Storage is lazy so an unavailable alias file cannot stop the board server.
    """
    LABEL_LIMIT = MAX_LABELS

    def __init__(self, state_dir):
        super().__init__(state_dir)
        self.path = self.directory / 'session-labels.json'
        self.lock_path = self.directory / 'session-labels.lock'
        self.initial_titles = InitialTitles(state_dir)

    def state_key(self):
        return _KeptRead.state_key(self), self.initial_titles.state_key()

    @staticmethod
    def _unavailable():
        return GoalError('보드 표시 제목을 안전하게 읽거나 저장하지 못했습니다. 기존 제목은 유지됩니다.',
                         'session_labels_unavailable', 503)

    def _read(self):
        settings.safe_path(self.path, private=True, allow_missing=True)
        try:
            fd = os.open(str(self.path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {'version': 1, 'revision': 0, 'labels': {}}
        try:
            with os.fdopen(fd, 'rb') as stream:
                if self._private_file(stream.fileno()).st_size > MAX_BYTES:
                    raise ValueError('file size')
                raw = stream.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise ValueError('file size')
            data = json.loads(raw)
            if (not isinstance(data, dict) or set(data) != {'version', 'revision', 'labels'}
                    or type(data['version']) is not int or data['version'] != 1
                    or type(data['revision']) is not int or data['revision'] < 0
                    or not isinstance(data['labels'], dict) or len(data['labels']) > self.LABEL_LIMIT):
                raise ValueError('store')
            for key, label in data['labels'].items():
                if (not isinstance(label, dict) or set(label) != {'source', 'title'}
                        or _identity(label['source']) != label['source'] or _key(label['source']) != key
                        or not label['title'] or _title(label['title']) != label['title']):
                    raise ValueError('label')
            return data
        except (GoalError, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
            raise self._unavailable() from None

    def named(self, text):
        """Labels whose title has `text` (lower case)."""
        with self._storage():
            return [label for label in self._read()['labels'].values() if text in label['title'].lower()]

    @staticmethod
    def _titles(source, title):
        original = next((source[key] for key in ('manualNativeTitle', 'initialTitle', 'title', 'name')
                         if isinstance(source.get(key), str) and source[key].strip()), '제목 없는 작업')
        original = scrub_text(original) if isinstance(original, str) else '제목 없는 작업'
        return {'titleAlias': title, 'originalTitle': original, 'displayTitle': title or original}

    @classmethod
    def _display(cls, source, title):
        return {'source': _identity(source), **cls._titles(source, title)}

    def set(self, source, title):
        identity, title = _identity(source), _title(title)
        key = _key(identity)
        initial = self.initial_titles.capture([source]).get(key)
        if initial:
            source = {**source, 'initialTitle': initial}
        with self._storage(write=True):
            data = self._read()
            old = data['labels'].get(key)
            if (old or {}).get('title') != title:
                if title is None:
                    data['labels'].pop(key, None)
                else:
                    if old is None and len(data['labels']) >= self.LABEL_LIMIT:
                        raise GoalError('보드 표시 제목의 저장 한도에 도달했습니다.', 'session_labels_full', 409)
                    data['labels'][key] = {'source': identity, 'title': title}
                data['revision'] += 1
                self._write(data)
            return {**self._display(source, title), 'revision': data['revision']}

    def decorate(self, snapshot, in_place=False):
        """`in_place`: the snapshot is the caller's own copy (Board.snapshot makes one) and its
        rows are decorated as they are instead of in a copy."""
        if not in_place:
            snapshot = copy.deepcopy(snapshot)
        sources = [{**row, 'host': host['name'], 'agent': agent}
                   for host in snapshot.get('hosts', []) for agent in ('codex', 'claude')
                   for row in (host.get('data') or {}).get(agent, [])]
        initial_error = None
        try:
            initial = self.initial_titles.capture(sources)
        except GoalError as exc:
            initial, initial_error = {}, exc
        try:
            with self._storage():
                data = self._read_cached()
        except GoalError as exc:
            return {**snapshot, 'sessionLabels': {'ok': False, **exc.payload}}
        for host in snapshot.get('hosts', []):
            for agent in ('codex', 'claude'):
                for row in (host.get('data') or {}).get(agent, []):
                    key = _row_key({**row, 'host': host['name'], 'agent': agent})
                    if key is None:
                        continue  # Unidentifiable rows stay visible, without an alias.
                    if key in initial:
                        row['initialTitle'] = initial[key]
                    title = data['labels'].get(key, {}).get('title')
                    earlier = row.get('continuedFrom') if agent == 'claude' and not title else None
                    if earlier:
                        # Claude Code sent that session to the background as this one: the name
                        # given to the conversation stays until this row gets one of its own.
                        earlier_key = _row_key({'host': host['name'], 'agent': 'claude', 'id': earlier,
                                                'sessionId': earlier, 'home': row.get('home')})
                        title = data['labels'].get(earlier_key, {}).get('title') if earlier_key else None
                    row.update(self._titles(row, title))
        return {**snapshot, 'sessionLabels': {'ok': initial_error is None, 'revision': data['revision'],
                **(initial_error.payload if initial_error else {})}}


class InitialTitles(SessionLabels):
    """Immutable automatic titles, separate from the user's explicit aliases."""
    LABEL_LIMIT = 20000

    def __init__(self, state_dir):
        Goals.__init__(self, state_dir)
        self.path = self.directory / 'session-initial-titles.json'
        self.lock_path = self.directory / 'session-initial-titles.lock'

    def state_key(self):
        return _KeptRead.state_key(self)

    def capture(self, sources):
        # Existing initial titles are immutable. Validate only new titles for writing.
        sources = list(sources)
        if not self.path.exists() and not any(
                isinstance(title := source.get('initialTitle'), str) and title.strip() and title != '(제목 없음)'
                for source in sources):
            return {}
        wanted = set()
        candidates = {}
        with self._storage():
            data = self._read_cached()
        for source in sources:
            key = _row_key(source)
            wanted.add(key)
            if key is None or key in data['labels']:
                continue
            value = source.get('initialTitle')
            if not isinstance(value, str) or not value.strip() or value == '(제목 없음)':
                continue
            try:
                identity = _identity(source)
                candidates[_key(identity)] = {'source': identity, 'title': _title(value)}
            except (GoalError, ValueError):
                continue
        missing = set(candidates)
        if missing:
            with self._storage(write=True):
                data = self._read()
                added = False
                for key in missing:
                    if key not in data['labels'] and len(data['labels']) < self.LABEL_LIMIT:
                        data['labels'][key] = candidates[key]
                        added = True
                if added:
                    data['revision'] += 1
                    self._write(data)
        # A page needs titles only for its own rows, including rows whose current title is empty.
        return {key: data['labels'][key]['title'] for key in wanted if key in data['labels']}


OPENER_LIMIT = 24


class SessionOpeners(SessionLabels):
    """Who opened a session for the user: the name a program gives itself when it starts
    one through the board on the user's behalf. Rows carry it as `openedBy`, and the list
    gathers those sessions under that name instead of among the user's own."""

    def __init__(self, state_dir):
        Goals.__init__(self, state_dir)
        self.path = self.directory / 'session-openers.json'
        self.lock_path = self.directory / 'session-openers.lock'

    def state_key(self):
        return _KeptRead.state_key(self)

    @staticmethod
    def _unavailable():
        return GoalError('세션을 연 프로그램 기록을 안전하게 읽거나 저장하지 못했습니다.', 'session_openers_unavailable', 503)

    @staticmethod
    def _name(value):
        if value is None or value == '':
            return None
        try:
            name = _title(value)
        except GoalError:
            name = None
        if not name or len(name) > OPENER_LIMIT:
            raise GoalError('세션을 연 프로그램 이름은 %d자 이내로 적어 주세요.' % OPENER_LIMIT, 'invalid_session_opener')
        return name

    def set(self, source, name):
        """Name the program that opened this session (None forgets it)."""
        identity, name = _identity(source), self._name(name)
        key = _key(identity)
        with self._storage(write=True):
            data = self._read()
            if (data['labels'].get(key) or {}).get('title') != name:
                data['labels'].pop(key, None)
                if name is not None:
                    # The newest record is the last one; a full store forgets its oldest.
                    while len(data['labels']) >= self.LABEL_LIMIT:
                        del data['labels'][next(iter(data['labels']))]
                    data['labels'][key] = {'source': identity, 'title': name}
                data['revision'] += 1
                self._write(data)
            return {'source': identity, 'openedBy': name, 'revision': data['revision']}

    def opened_by(self):
        """A lookup of the program that opened a session, from one read of the records."""
        if _lstat_key(self.path) is None:
            return lambda source: None
        with self._storage():
            labels = (self._read_cached() or {}).get('labels', {})
        def names(source):
            return (source.get('host'), source.get('agent'), source.get('sessionId') or source.get('id'))
        found = {names(row['source']): row['title'] for row in labels.values()}
        return lambda source: found.get(names(source)) if isinstance(source, dict) else None

    def decorate(self, snapshot, in_place=False):
        if not in_place:
            snapshot = copy.deepcopy(snapshot)
        try:
            with self._storage():
                # Nothing recorded yet (most boards): no file to open on every list read.
                data = self._read_cached() if _lstat_key(self.path) is not None else {'revision': 0, 'labels': {}}
        except GoalError as exc:
            return {**snapshot, 'sessionOpeners': {'ok': False, **exc.payload}}
        names = data['labels']
        for host in snapshot.get('hosts', []) if names else []:
            claude = {row.get('sessionId') or row.get('id'): row for row in (host.get('data') or {}).get('claude', [])}
            for agent in ('codex', 'claude'):
                for row in (host.get('data') or {}).get(agent, []):
                    key = _row_key({**row, 'host': host['name'], 'agent': agent})
                    found = names.get(key) if key else None
                    earlier, hops = row.get('continuedFrom') if agent == 'claude' else None, 0
                    while not found and earlier and hops < 8:
                        # A conversation Claude Code carried on as a new session keeps its opener.
                        earlier_key = _row_key({'host': host['name'], 'agent': 'claude', 'id': earlier,
                                                'sessionId': earlier, 'home': row.get('home')})
                        found = names.get(earlier_key) if earlier_key else None
                        earlier, hops = (claude.get(earlier) or {}).get('continuedFrom'), hops + 1
                    if found:
                        row['openedBy'] = found['title']
        return {**snapshot, 'sessionOpeners': {'ok': True, 'revision': data['revision']}}


# ---------- read marks ----------
MAX_SEEN = 2000


class SessionSeen(_KeptRead, Goals):
    """The private-file, flock and atomic-write contract of the goal store, for one small
    file. `since` is when this board started keeping it: a session that last changed
    before then is not called unread (its first deploy lights nothing up)."""
    NAME, ROW_FIELD, SNAPSHOT_FIELD, CODE = 'session-seen', 'seenAt', 'sessionSeen', 'session_seen'
    WHAT = '읽음 기록'

    def __init__(self, state_dir, clock=time.time):
        super().__init__(state_dir)
        self.path = self.directory / (self.NAME + '.json')
        self.lock_path = self.directory / (self.NAME + '.lock')
        self.clock = clock

    def _unavailable(self):
        return GoalError(self.WHAT + '을 안전하게 읽거나 저장하지 못했습니다.', self.CODE + '_unavailable', 503)

    def _decorate_mark(self, row, at):
        row[self.ROW_FIELD] = at

    def _read(self):
        settings.safe_path(self.path, private=True, allow_missing=True)
        try:
            fd = os.open(str(self.path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        try:
            with os.fdopen(fd, 'rb') as stream:
                if self._private_file(stream.fileno()).st_size > MAX_BYTES:
                    raise ValueError('file size')
                raw = stream.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise ValueError('file size')
            data = json.loads(raw)
            if (not isinstance(data, dict) or set(data) != {'version', 'since', 'seen'}
                    or data['version'] != 1 or type(data['since']) is not int
                    or not isinstance(data['seen'], dict) or len(data['seen']) > MAX_SEEN):
                raise ValueError('store')
            for key, row in data['seen'].items():
                if (not isinstance(row, dict) or set(row) != {'source', 'at'} or type(row['at']) is not int
                        or _identity(row['source']) != row['source'] or _key(row['source']) != key):
                    raise ValueError('row')
            return data
        except (GoalError, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
            raise self._unavailable() from None

    def mark(self, source, at):
        """The session was looked at as of its update time `at` (never moves back).
        Returns ({'seenAt'}, whether anything was written)."""
        if type(at) is not int or at < 0:
            raise GoalError('기록할 시점이 올바르지 않습니다.', 'invalid_' + self.CODE)
        identity = _identity(source)
        key = _key(identity)
        with self._storage(write=True):
            data = self._read() or {'version': 1, 'since': int(self.clock()), 'seen': {}}
            row = data['seen'].get(key)
            if row and row['at'] >= at:
                return {'seenAt': row['at']}, False
            data['seen'][key] = {'source': identity, 'at': at}
            if len(data['seen']) > MAX_SEEN:
                oldest = sorted(data['seen'], key=lambda item: data['seen'][item]['at'])
                for stale in oldest[:len(data['seen']) - MAX_SEEN]:
                    del data['seen'][stale]
            self._write(data)
            return {'seenAt': at}, True

    def unmark(self, source):
        """Forget the session's mark. Returns whether anything was written."""
        key = _key(_identity(source))
        with self._storage(write=True):
            data = self._read()
            if not data or key not in data['seen']:
                return False
            del data['seen'][key]
            self._write(data)
            return True

    def decorate(self, snapshot, in_place=False):
        """Each row's `seenAt` (None when never looked at here) and the board's `since`.
        `in_place` as for SessionLabels.decorate."""
        if not in_place:
            snapshot = copy.deepcopy(snapshot)
        try:
            with self._storage():
                data = self._read_cached()
            if data is None:
                # The first read starts the record: what changed before now counts as read.
                with self._storage(write=True):
                    data = self._read()
                    if data is None:
                        data = {'version': 1, 'since': int(self.clock()), 'seen': {}}
                        self._write(data)
            self.warned = False
        except GoalError as exc:
            if not getattr(self, 'warned', False):
                self.warned = True
                sys.stderr.write('%s을 읽지 못했습니다 (%s). 이 표시를 끈 채로 둡니다.\n' % (self.WHAT, exc.payload.get('code')))
            return {**snapshot, self.SNAPSHOT_FIELD: {'ok': False, **exc.payload}}
        for host in snapshot.get('hosts', []):
            for agent in ('codex', 'claude'):
                for row in (host.get('data') or {}).get(agent, []):
                    key = _row_key({**row, 'host': host['name'], 'agent': agent})
                    if key is None:
                        continue
                    found = data['seen'].get(key)
                    self._decorate_mark(row, found['at'] if found else None)
        return {**snapshot, self.SNAPSHOT_FIELD: {'ok': True, 'since': data['since']}}


class SessionTidied(SessionSeen):
    """When a session was put away from the list: ended from the board, or 목록에서 정리.
    The list counts it as old until it changes again (the screen allows the shutdown's own
    writes a short grace). Display only: the native session and its history stay as they are."""
    NAME, ROW_FIELD, SNAPSHOT_FIELD, CODE = 'session-tidied', 'tidiedAt', 'sessionTidied', 'session_tidied'
    WHAT = '목록 정리 기록'


class SessionRemoved(SessionSeen):
    """When a session was removed from the list (목록에서 지우기). Unlike a tidy it stays away
    after it changes again; the screen includes it only when explicitly requested.
    Display only: the native session and its history stay as they are."""
    NAME, ROW_FIELD, SNAPSHOT_FIELD, CODE = 'session-removed', 'removedAt', 'sessionRemoved', 'session_removed'
    WHAT = '목록에서 지운 기록'


    def __init__(self, state_dir, clock=time.time):
        super().__init__(state_dir, clock)
        self.legacy = SessionSeen(state_dir, clock)
        self.legacy.path, self.legacy.lock_path = self.path, self.lock_path
        self.legacy.WHAT, self.legacy.CODE = self.WHAT, self.CODE
        self.path = self.directory / 'session-removed.sqlite'
        self.lock_path = self.path.with_name(self.path.name + '-journal')

    def _initialize(self, db):
        db.execute('CREATE TABLE marks (identity TEXT PRIMARY KEY, at INTEGER NOT NULL)')
        db.execute('CREATE TABLE metadata (since INTEGER NOT NULL)')
        with self.legacy._storage():
            old = self.legacy._read()
        db.execute('INSERT INTO metadata VALUES (?)', (old['since'] if old else int(self.clock()),))
        if old:
            db.executemany('INSERT INTO marks VALUES (?, ?)', ((key, row['at']) for key, row in old['seen'].items()))

    @contextmanager
    def _database(self, *, write=False):
        from session_recovery import private_sqlite
        try:
            with private_sqlite(self.directory, self.path, self._initialize, write=write) as db:
                yield db
        except (OSError, ValueError, sqlite3.Error):
            raise self._unavailable() from None

    def mark(self, source, at):
        if type(at) is not int or at < 0:
            raise GoalError('기록할 시점이 올바르지 않습니다.', 'invalid_' + self.CODE)
        key = _key(_identity(source))
        with self._database(write=True) as db:
            old = db.execute('SELECT at FROM marks WHERE identity=?', (key,)).fetchone()
            if old and old[0] >= at:
                return {'seenAt': old[0]}, False
            db.execute('INSERT INTO marks VALUES (?, ?) ON CONFLICT(identity) DO UPDATE SET at=excluded.at', (key, at))
            return {'seenAt': at}, True

    def unmark(self, source):
        key = _key(_identity(source))
        with self._database(write=True) as db:
            return db.execute('DELETE FROM marks WHERE identity=?', (key,)).rowcount > 0

    def decorate(self, snapshot, in_place=False):
        if not in_place:
            snapshot = copy.deepcopy(snapshot)
        try:
            with self._database() as db:
                since = db.execute('SELECT since FROM metadata').fetchone()[0]
                for host in snapshot.get('hosts', []):
                    for agent in ('codex', 'claude'):
                        for row in (host.get('data') or {}).get(agent, []):
                            key = _row_key({**row, 'host': host['name'], 'agent': agent})
                            if key is not None:
                                found = db.execute('SELECT at FROM marks WHERE identity=?', (key,)).fetchone()
                                row[self.ROW_FIELD] = found[0] if found else None
        except GoalError as exc:
            return {**snapshot, self.SNAPSHOT_FIELD: {'ok': False, **exc.payload}}
        return {**snapshot, self.SNAPSHOT_FIELD: {'ok': True, 'since': since}}


class SessionOpened(SessionSeen):
    """When a session's conversation was last opened on this board (any device): the list
    orders its older sessions by it."""
    NAME, ROW_FIELD, SNAPSHOT_FIELD, CODE = 'session-opened', 'openedAt', 'sessionOpened', 'session_opened'
    WHAT = '대화를 연 기록'

    def _decorate_mark(self, row, at):
        super()._decorate_mark(row, at)
        # Retained locators also have an automatic openedAt. This field comes only from this store.
        if at is None:
            row.pop('userOpenedAt', None)
        else:
            row['userOpenedAt'] = at

    def sources(self):
        with self._storage():
            data = self._read_cached()
        marks = (data or {}).get('seen', {})
        return [dict(mark['source']) for mark in marks.values() if mark['at'] > 0]


class SessionAutoClosed(SessionSeen):
    """When the board's idle sweep ended a conversation's run. Not a mark on the listed rows:
    the first list keeps the recent ones findable (Handler.retained_user_sessions)."""
    NAME, ROW_FIELD, SNAPSHOT_FIELD, CODE = 'session-auto-closed', 'autoClosedAt', 'sessionAutoClosed', 'session_auto_closed'
    WHAT = '자동 정리 기록'

    def recent(self, seconds, limit):
        """{row key: (source, at)} of the newest `limit` marks of the last `seconds`."""
        if _lstat_key(self.path) is None:
            return {}  # Nothing was ever ended: no file to open on every list read.
        with self._storage():
            marks = (self._read_cached() or {}).get('seen', {})
        since = self.clock() - seconds
        newest = sorted(((mark['at'], key) for key, mark in marks.items() if mark['at'] >= since), reverse=True)[:limit]
        return {key: (dict(marks[key]['source']), at) for at, key in newest}


class SessionUserInput(SessionSeen):
    """When the user last wrote into a session on this board (a message, a menu answer, keys in
    its terminal), as opposed to a program acting for him. Not a mark on the listed rows: a
    session he took over is no longer one its program's window may be ended for."""
    NAME, ROW_FIELD, SNAPSHOT_FIELD, CODE = 'session-user-input', 'userInputAt', 'sessionUserInput', 'session_user_input'
    WHAT = '직접 보낸 기록'

    def used(self):
        """A lookup of whether the user wrote into a session, from one read of the records."""
        if _lstat_key(self.path) is None:
            return lambda source: False
        with self._storage():
            marks = (self._read_cached() or {}).get('seen', {})
        def names(source):
            return (source.get('host'), source.get('agent'), source.get('sessionId') or source.get('id'))
        found = {names(mark['source']) for mark in marks.values()}
        return lambda source: isinstance(source, dict) and names(source) in found


class SessionPinned(SessionSeen):
    """Board favorites, shared by devices without modifying native session metadata."""
    NAME, ROW_FIELD, SNAPSHOT_FIELD, CODE = 'session-pinned', 'pinnedAt', 'sessionPinned', 'session_pinned'
    WHAT = '상단 고정 기록'

    def sources(self):
        """Fresh persisted pins, including sessions absent from the native picker."""
        with self.protection() as sources:
            return sources

    @contextmanager
    def protection(self):
        """Order successful pin writes before or after a protected native operation."""
        failure = None
        with self._storage():
            data = self._read()
            try:
                yield [copy.deepcopy(row['source']) for row in (data or {}).get('seen', {}).values()]
            except BaseException as exc:
                # _storage translates ValueError/OSError into a store failure. A native
                # result must keep its dispatch proof (or uncertainty) after unlocking.
                failure = exc
        if failure is not None:
            raise failure


class BoardPreferences(_KeptRead, Goals):
    """Small shared UI preferences; never credentials, drafts or native settings."""
    NAME, FIELD, MAX_FILE = 'board-preferences', 'quickReplies', 16384
    CONFLICT = ('다른 기기에서 문구를 바꿨습니다. 최신 문구를 확인한 뒤 다시 저장해 주세요.', 'preferences_conflict')

    def __init__(self, state_dir):
        super().__init__(state_dir)
        self.path = self.directory / (self.NAME + '.json')
        self.lock_path = self.directory / (self.NAME + '.lock')

    def _unavailable(self):
        return GoalError('빠른 답장 설정을 읽거나 저장하지 못했습니다. 편집 내용은 유지됩니다.',
                         'preferences_unavailable', 503)

    @staticmethod
    def rows(value):
        if (not isinstance(value, list) or len(value) > 12 or any(
                not isinstance(row, str) or not row.strip() or len(row) > 200 or
                any(unicodedata.category(char) in ('Cc', 'Cs') for char in row) for row in value)):
            raise GoalError('빠른 답장은 한 줄 200자, 최대 12개까지 저장할 수 있습니다.', 'invalid_quick_replies')
        return [row.strip() for row in value]

    def _valid(self, value):
        """The stored form of `value`, or a GoalError."""
        return self.rows(value)

    @staticmethod
    def _empty():
        """The value before anything is saved: None keeps each browser's own phrases."""
        return None

    def _read(self):
        settings.safe_path(self.path, private=True, allow_missing=True)
        try:
            fd = os.open(str(self.path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {'version': 1, 'revision': 0, self.FIELD: self._empty()}
        try:
            with os.fdopen(fd, 'rb') as stream:
                if self._private_file(stream.fileno()).st_size > self.MAX_FILE:
                    raise ValueError('size')
                data = json.loads(stream.read(self.MAX_FILE + 1))
            if (not isinstance(data, dict) or set(data) != {'version', 'revision', self.FIELD} or
                    type(data['version']) is not int or data['version'] != 1 or
                    type(data['revision']) is not int or data['revision'] < 0 or
                    data[self.FIELD] != self._empty() and self._valid(data[self.FIELD]) != data[self.FIELD]):
                raise ValueError('format')
            return data
        except (GoalError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            raise self._unavailable() from None

    def snapshot(self):
        with self._storage():
            data = self._read()
            return {'ok': True, 'revision': data['revision'], self.FIELD: data[self.FIELD]}

    def _set(self, value, revision):
        value = self._valid(value)
        if type(revision) is not int or revision < 0:
            raise GoalError('저장할 설정 버전을 다시 확인해 주세요.', 'invalid_preferences_revision')
        with self._storage(write=True):
            data = self._read()
            if data[self.FIELD] != value:
                if data['revision'] != revision:
                    raise GoalError(*self.CONFLICT, 409)
                data.update({self.FIELD: value, 'revision': data['revision'] + 1})
                if len(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()) + 1 > self.MAX_FILE:
                    raise GoalError('저장할 내용이 너무 큽니다. 일부를 줄인 뒤 다시 저장해 주세요.', 'preferences_too_large')
                self._write(data)
            return {'ok': True, 'revision': data['revision'], self.FIELD: data[self.FIELD]}

    def set_quick_replies(self, rows, revision):
        return self._set(rows, revision)


FAVORITE_CATEGORY_LIMIT, FAVORITE_CATEGORY_NAME, FAVORITE_CATEGORY_KEY = 500, 24, 600


class FavoriteCategories(BoardPreferences):
    """The name each favorite is grouped under, shared by the board's devices: a session's display
    key (host, agent, home and transcript id joined by U+0001, as the pages build it) to a short
    name. A page sends only the keys it changes, so two devices naming different favorites do not
    overwrite each other; the same key changed twice keeps the later one."""
    NAME, FIELD, MAX_FILE = 'board-favorite-categories', 'categories', 262144
    INVALID = ('즐겨찾기 카테고리는 이름 24자, 최대 500개까지 저장할 수 있습니다.', 'invalid_favorite_categories')

    def _unavailable(self):
        return GoalError('즐겨찾기 카테고리를 읽거나 저장하지 못했습니다. 잠시 뒤 다시 시도해 주세요.',
                         'favorite_categories_unavailable', 503)

    @staticmethod
    def _empty():
        return {}

    @staticmethod
    def _key(key):
        return (isinstance(key, str) and 0 < len(key) <= FAVORITE_CATEGORY_KEY and key.strip() == key and
                not any(char in '\x00\r\n' or unicodedata.category(char) == 'Cs' for char in key))

    @staticmethod
    def _name(name):
        return (isinstance(name, str) and 0 < len(name) <= FAVORITE_CATEGORY_NAME and name.strip() == name and
                name != '미분류' and not any(unicodedata.category(char) in ('Cc', 'Cs') for char in name))

    def _valid(self, value):
        if (not isinstance(value, dict) or len(value) > FAVORITE_CATEGORY_LIMIT or
                any(not self._key(key) or not self._name(name) for key, name in value.items())):
            raise GoalError(*self.INVALID)
        return dict(value)

    def change(self, changes):
        """Set (a name) or clear (an empty string) each given key; every other key is kept."""
        if (not isinstance(changes, dict) or not changes or len(changes) > FAVORITE_CATEGORY_LIMIT or
                any(not self._key(key) or not isinstance(name, str) for key, name in changes.items())):
            raise GoalError(*self.INVALID)
        changes = {key: name.strip() for key, name in changes.items()}
        if any(name and not self._name(name) for name in changes.values()):
            raise GoalError(*self.INVALID)
        with self._storage(write=True):
            data = self._read()
            rows = dict(data[self.FIELD])
            for key, name in changes.items():
                if name:
                    rows[key] = name
                else:
                    rows.pop(key, None)
            if rows != data[self.FIELD]:
                data.update({self.FIELD: self._valid(rows), 'revision': data['revision'] + 1})
                if len(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()) + 1 > self.MAX_FILE:
                    raise GoalError(*self.INVALID)
                self._write(data)
            return {'ok': True, 'revision': data['revision'], self.FIELD: data[self.FIELD]}


PROMPT_LIMIT, PROMPT_TITLE_LIMIT, PROMPT_BODY_LIMIT = 20, 40, 4000
# The board takes a message that opens like "/model" for one of its own commands, never sent.
BOARD_COMMAND = re.compile(r'/[a-z]+(?:\s|$)')


class SavedPrompts(BoardPreferences):
    """Saved prompts: a short title and a multi-line body each, shared by the board's devices.
    The list's poll carries only the revision (summary); a page reads the bodies when it changes.
    The file stays under the 64 KiB a JSON request may be, so a list that fits is also one a page
    can send."""
    NAME, FIELD, MAX_FILE = 'board-prompts', 'prompts', 61440
    CONFLICT = ('다른 기기에서 저장 프롬프트를 바꿨습니다. 최신 프롬프트를 확인한 뒤 다시 저장해 주세요.', 'prompts_conflict')
    MODES = ('send', 'insert')

    def _unavailable(self):
        return GoalError('저장 프롬프트를 읽거나 저장하지 못했습니다. 편집 내용은 유지됩니다.', 'prompts_unavailable', 503)

    @staticmethod
    def _empty():
        return []

    @staticmethod
    def _bad(message):
        return GoalError(message, 'invalid_prompts')

    def _valid(self, value):
        if not isinstance(value, list) or len(value) > PROMPT_LIMIT:
            raise self._bad(f'저장 프롬프트는 {PROMPT_LIMIT}개까지 저장할 수 있습니다.')
        rows = []
        for number, row in enumerate(value, 1):
            if not isinstance(row, dict) or set(row) != {'title', 'body', 'mode'} or row['mode'] not in self.MODES:
                raise self._bad(f'{number}번째 프롬프트의 형식을 확인해 주세요.')
            title, body = row['title'], row['body']
            if (not isinstance(title, str) or not title.strip() or len(title) > PROMPT_TITLE_LIMIT
                    or any(unicodedata.category(char) in ('Cc', 'Cs') or '\u202a' <= char <= '\u202e'
                           or '\u2066' <= char <= '\u2069' for char in title)):
                raise self._bad(f'{number}번째 프롬프트의 제목은 제어문자 없이 {PROMPT_TITLE_LIMIT}자 이내로 적어 주세요.')
            # Line breaks and tabs are the body's own; any other control character is not text.
            if (not isinstance(body, str) or not body.strip() or len(body) > PROMPT_BODY_LIMIT
                    or any(unicodedata.category(char) == 'Cs' or unicodedata.category(char) == 'Cc'
                           and char not in '\n\t' for char in body)):
                raise self._bad(f'{number}번째 프롬프트의 본문은 제어문자 없이 {PROMPT_BODY_LIMIT}자 이내로 적어 주세요.')
            if BOARD_COMMAND.match(body.strip()):
                raise self._bad(f'{number}번째 프롬프트의 본문이 /영문으로 시작해 보드 명령으로 처리됩니다. 앞에 다른 글자를 넣어 주세요.')
            rows.append({'title': title.strip(), 'body': body.strip(), 'mode': row['mode']})
        return rows

    def summary(self):
        """What the list's poll carries: whether the prompts read, and their revision."""
        with self._storage():
            return {'ok': True, 'revision': self._read_cached()['revision']}

    def set_prompts(self, prompts, revision):
        return self._set(prompts, revision)
