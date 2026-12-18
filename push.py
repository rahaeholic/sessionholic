"""Phone notifications for sessions that need you or finished, without message payloads.

The board sends an empty, VAPID-signed Web Push message (RFC 8030, RFC 8292) to each
subscribed browser. Its service worker then reads what to show from this board's
`/api/push/pending`, so no conversation text passes through a push service and no
payload encryption is needed. The ES256 signature comes from the system `openssl`.

Only general sessions notify: a session that starts waiting for your answer, and one
that stops after working at least `MIN_WORK` seconds. Agent-started, bot and one-shot
sessions, unknown runtimes and stale rows never do. The first view of a session is a
baseline, and the last seen phases are saved so a restart does not repeat an alert.
While at least one browser is subscribed, hosts are refreshed every board interval
even with no screen open; with none, nothing runs in the background.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
import urllib.error
import urllib.request

# Browser push services; the board never posts to any other host a browser hands it.
PUSH_HOSTS = (re.compile(r"fcm\.googleapis\.com"), re.compile(r"android\.googleapis\.com"),
              re.compile(r"updates\.push\.services\.mozilla\.com"),
              re.compile(r"(?:[a-z0-9-]+\.)*push\.apple\.com"),
              re.compile(r"(?:[a-z0-9-]+\.)*notify\.windows\.com"))
# The VAPID `sub` claim: a contact URL for push services, never this board's address.
SUBJECT = "https://github.com/RyanKwon87/sessionholic"
OPENSSL = "/usr/bin/openssl"
MAX_SUBSCRIPTIONS = 16
MAX_ENDPOINT = 2048
MAX_LABEL = 80
MAX_PENDING = 20
MIN_WORK = 120            # seconds of work (until the row's last update) before a stop counts as finished
RETRY = 60                # a device whose last wake-up failed for a passing reason is tried again,
RETRY_LIMIT = 6           # ... with doubling waits (1, 2, 4 ... minutes), this many times at most
ACK_RETRY = 120           # a successful wake-up whose notice was not acknowledged
PENDING_TTL = 3600        # a notice nobody read for an hour is dropped, not shown late
FRESH = 30 * 60           # a row last updated longer ago never notifies
SEEN_LIMIT = 4000
SEEN_TTL = 7 * 24 * 3600
TICK = 15.0
SEND_TIMEOUT = 10
AGENTS = {"claude": "Claude Code", "codex": "Codex"}
FINISHED = ("idle", "done", "closed")
FINISH_SETTLE = 30  # A brief pause between continuing turns is not a finished response alert.
DISABLED = "이 보드는 알림을 끈 채 실행 중입니다(--no-push)."


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def subscription_id(endpoint):
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:32]


def valid_endpoint(endpoint):
    """An https URL on a known push service: a plain host name, no credentials, brackets,
    port other than 443 or fragment. (Python 3.9's urlsplit reads `[a].b` as host `a`, so
    the whole netloc must be that host name.)"""
    if not isinstance(endpoint, str) or not 0 < len(endpoint) <= MAX_ENDPOINT or any(c.isspace() for c in endpoint):
        return False
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    host, netloc = (parts.hostname or "").lower(), parts.netloc.lower()
    return (parts.scheme == "https" and port in (None, 443) and netloc in (host, host + ":443")
            and re.fullmatch(r"[a-z0-9.-]+", host) is not None
            and not parts.fragment and parts.path.startswith("/") and len(parts.path) > 1
            and any(pattern.fullmatch(host) for pattern in PUSH_HOSTS))


def write_private(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(path))
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def read_private(path, default):
    try:
        if path.is_symlink() or path.stat().st_uid != os.getuid():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def der_signature(der):
    """An ECDSA DER signature as the raw 64-byte r||s that JOSE ES256 uses."""
    if len(der) < 8 or der[0] != 0x30:
        raise ValueError("서명 형식이 올바르지 않습니다.")
    index = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
    values = []
    for _ in range(2):
        if der[index] != 0x02:
            raise ValueError("서명 형식이 올바르지 않습니다.")
        length = der[index + 1]
        number = der[index + 2:index + 2 + length].lstrip(b"\0")
        if len(number) > 32:
            raise ValueError("서명 형식이 올바르지 않습니다.")
        values.append(number.rjust(32, b"\0"))
        index += 2 + length
    return values[0] + values[1]


class Vapid:
    """One P-256 key for this board, kept private under its state folder."""

    def __init__(self, directory, openssl=OPENSSL, clock=time.time):
        self.path = Path(directory) / "vapid.pem"
        self.openssl, self.clock = openssl, clock
        self.lock = threading.Lock()
        self.public, self.tokens = None, {}

    def available(self):
        return bool(self.openssl) and os.access(self.openssl, os.X_OK)

    def _run(self, args, data=None):
        done = subprocess.run([self.openssl] + args, input=data, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=10)
        if done.returncode != 0:
            raise RuntimeError("알림 서명 키를 준비하지 못했습니다.")
        return done.stdout

    def _key(self):
        if not self.path.exists():
            # The PEM comes back on stdout and is written private here; no umask change.
            pem = self._run(["ecparam", "-name", "prime256v1", "-genkey", "-noout"])
            if b"PRIVATE KEY" not in pem:
                raise RuntimeError("알림 서명 키를 만들지 못했습니다.")
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = self.path.with_name("vapid." + secrets.token_hex(6) + ".tmp")
            descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(pem)
                os.replace(str(temporary), str(self.path))
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        if self.path.is_symlink() or self.path.stat().st_uid != os.getuid():
            raise RuntimeError("알림 서명 키 파일이 안전하지 않습니다.")
        os.chmod(str(self.path), 0o600)
        return str(self.path)

    def public_key(self):
        with self.lock:
            if self.public is None:
                der = self._run(["ec", "-in", self._key(), "-pubout", "-outform", "DER"])
                point = der[-65:]
                if len(der) < 65 or point[0] != 0x04:
                    raise RuntimeError("알림 서명 키를 읽지 못했습니다.")
                self.public = b64url(point)
            return self.public

    def authorization(self, endpoint):
        parts = urlsplit(endpoint)
        audience = "%s://%s" % (parts.scheme, parts.hostname)
        now = int(self.clock())
        with self.lock:
            cached = self.tokens.get(audience)
            if cached and cached[1] - now > 3600:
                token = cached[0]
            else:
                expires = now + 12 * 3600
                header = b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
                claims = b64url(json.dumps({"aud": audience, "exp": expires, "sub": SUBJECT},
                                           separators=(",", ":")).encode())
                signing = (header + "." + claims).encode("ascii")
                signature = der_signature(self._run(["dgst", "-sha256", "-sign", self._key()], signing))
                token = header + "." + claims + "." + b64url(signature)
                self.tokens[audience] = (token, expires)
        return "vapid t=%s, k=%s" % (token, self.public_key())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A push service answers itself; a redirect would send the board somewhere else."""
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_post(url, headers, timeout=SEND_TIMEOUT):
    # An empty body: urllib would otherwise label it a form submission.
    request = urllib.request.Request(url, data=b"", headers={"Content-Type": "application/octet-stream", **headers},
                                     method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, {}, b""
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(512)
        except OSError:
            pass
        return exc.code, dict(exc.headers or {}), body


class PushService:
    def __init__(self, board, state_dir, classify=None, labels=None, sender=None, vapid=None,
                 clock=time.time, monotonic=time.monotonic, log_prefix="세션 알림", enabled=True, woni=None,
                 sessions=None):
        self.board, self.log_prefix, self.enabled = board, log_prefix, enabled
        # The list every phase is read from: the board's own, plus what another writer (ACP chat) lists.
        self.sessions = sessions or (lambda: self.board.snapshot())
        self.directory = Path(state_dir) / "push"
        self.classify = classify or (lambda host, row: "general")
        self.labels = labels or (lambda snapshot: snapshot)
        self.sender = sender or http_post
        self.vapid = vapid or Vapid(self.directory, openssl=shutil.which("openssl", path="/usr/bin:/opt/homebrew/bin") or OPENSSL)
        self.clock, self.monotonic = clock, monotonic
        self.woni = woni
        self.lock = threading.RLock()
        self.wake, self.closed, self.thread = threading.Event(), False, None
        self.subscriptions = [row for row in read_private(self.directory / "subscriptions.json", [])
                              if isinstance(row, dict) and valid_endpoint(row.get("endpoint"))
                              and row.get("id") == subscription_id(row["endpoint"])][:MAX_SUBSCRIPTIONS]
        seen = read_private(self.directory / "seen.json", {})
        saved = seen if isinstance(seen, dict) and seen.get("version") == 2 else {}
        self.seen = saved.get("seen", {}) if saved else seen if isinstance(seen, dict) else {}
        if not isinstance(self.seen, dict):
            self.seen = {}
        self.woni_seen = saved.get("woni", {}) if isinstance(saved.get("woni", {}), dict) else {}
        registered = {row["id"] for row in self.subscriptions}
        pending = saved.get("pending", {})
        self.pending = {key: self._fresh(value) for key, value in pending.items()
                        if key in registered and isinstance(value, list)} if isinstance(pending, dict) else {}
        wake = saved.get("wake", {})
        self.last_wake = {key: value for key, value in wake.items() if key in registered and isinstance(value, (int, float))} if isinstance(wake, dict) else {}
        self.retry_after, self.reported, self.failed = {}, set(), {}
        # Hosts looked at by this process: a session first seen on one of them is new.
        self.observed_hosts = set()
        self.last_poll = -1e9
        self.woni_wake, self.woni_thread = threading.Event(), None

    # ---------- subscriptions ----------
    def status(self, identifier=None):
        """`registered` tells a browser whether the board still has its subscription."""
        available = self.enabled and self.vapid.available()
        result = {"available": available, "subscriptions": len(self.subscriptions)}
        if isinstance(identifier, str) and re.fullmatch(r"[a-f0-9]{32}", identifier):
            with self.lock:
                result["registered"] = any(row["id"] == identifier for row in self.subscriptions)
        if available:
            try:
                result["publicKey"] = self.vapid.public_key()
            except (RuntimeError, OSError, subprocess.SubprocessError):
                result.update(available=False, reason="알림 서명 키를 준비하지 못했습니다.")
        else:
            result["reason"] = (DISABLED if not self.enabled else "이 보드에서는 알림을 보낼 수 없습니다.")
        return result

    def subscribe(self, data):
        if not self.enabled:
            raise RuntimeError(DISABLED)
        subscription = data.get("subscription") if isinstance(data, dict) else None
        endpoint = subscription.get("endpoint") if isinstance(subscription, dict) else None
        if not valid_endpoint(endpoint):
            raise ValueError("이 브라우저의 알림 주소를 사용할 수 없습니다.")
        label = data.get("label") if isinstance(data.get("label"), str) else ""
        label = re.sub(r"\s+", " ", label).strip()[:MAX_LABEL]
        identifier = subscription_id(endpoint)
        with self.lock:
            rows = [row for row in self.subscriptions if row["id"] != identifier]
            if len(rows) >= MAX_SUBSCRIPTIONS:
                raise ValueError("알림을 받는 기기가 너무 많습니다. 쓰지 않는 기기에서 알림을 꺼 주세요.")
            rows.append({"id": identifier, "endpoint": endpoint, "label": label, "createdAt": int(self.clock())})
            self._save_subscriptions(rows)
            self.retry_after.pop(identifier, None)
        self.wake.set()
        self.woni_wake.set()
        return {"ok": True, "id": identifier, "subscriptions": len(rows)}

    def unsubscribe(self, data):
        endpoint = data.get("endpoint") if isinstance(data, dict) else None
        if not isinstance(endpoint, str) or len(endpoint) > MAX_ENDPOINT:
            raise ValueError("알림 주소가 올바르지 않습니다.")
        identifier = subscription_id(endpoint)
        with self.lock:
            rows = [row for row in self.subscriptions if row["id"] != identifier]
            if len(rows) != len(self.subscriptions):
                self._save_subscriptions(rows)
            self.pending.pop(identifier, None)
            self.last_wake.pop(identifier, None)
            self._save_seen(int(self.clock()))
        return {"ok": True, "subscriptions": len(rows)}

    def _save_subscriptions(self, rows):
        write_private(self.directory / "subscriptions.json", rows)
        self.subscriptions = rows

    def pending_for(self, identifier, retain=False):
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise ValueError("알림 기기 정보가 올바르지 않습니다.")
        phases = self.current_phases()
        with self.lock:
            removed = self.prune_pending(phases)
            notices = [item for item in self._fresh(self.pending.get(identifier, []))
                       if self.notice_current(item, phases) is True]
            if not retain:
                # Older workers consume only what was returned; an unconfirmed/deferred
                # notice must remain queued until it can actually be displayed.
                delivered = {item['noticeId'] for item in notices}
                self.pending[identifier] = [item for item in self.pending.get(identifier, [])
                                            if item.get('noticeId') not in delivered]
            if not retain or removed:
                self._save_seen(int(self.clock()))
            result = {"notifications": [dict(item) for item in notices]}
            if retain:
                result['dismissTags'] = sorted(removed | {tag for tag, phase in phases.items() if phase == 'working'})[:500]
            return result

    @staticmethod
    def row_key(host, agent, row):
        identifier = row.get('id')
        if not identifier and agent == 'claude':
            identifier = '~{}:{}:{}:{}'.format(*(row.get(name) if row.get(name) is not None else ''
                                                 for name in ('pid', 'sessionId', 'cwd', 'startedAt')))
        return '|'.join([host['name'], agent, row.get('home') or '', str(identifier)]) if identifier else None

    def current_phases(self, snapshot=None):
        phases = {}
        snapshot = self.sessions() if snapshot is None else snapshot
        registry = getattr(self.board, 'runtime_observations', None)
        for host in snapshot.get('hosts') or []:
            data = host.get('data') if isinstance(host.get('data'), dict) else {}
            for agent in ('codex', 'claude'):
                for row in data.get(agent) or []:
                    if not isinstance(row, dict):
                        continue
                    key = self.row_key(host, agent, row)
                    if not key:
                        continue
                    # A conversation ACP chat writes has ACP's phase: the native runtime observer reads it closed.
                    acp = isinstance(row.get('acp'), dict) and row['acp'].get('state') != 'terminal'
                    annotation = registry.current({**row, 'host': host['name'], 'agent': agent}) if registry and not acp else None
                    observation = (annotation or {}).get('runtimeObservation') or row.get('runtimeObservation')
                    phase = str(row.get('phase') or 'unknown') if row.get('runtimeKnown') is not False else 'unknown'
                    if isinstance(observation, dict):
                        phase = observation.get('phase', 'unknown') if observation.get('known') and observation.get('expiresAt', 0) > self.clock() else 'unknown'
                    phases['session:' + key] = phase if host.get('ok') else 'unknown'
        return phases

    def notice_current(self, notice, phases):
        tag = notice.get('tag', '')
        if not tag.startswith('session:'):
            return True  # Explicit connection tests have no native session.
        phase = phases.get(tag, 'unknown')
        if phase == 'unknown':
            return None  # Keep it queued, without waking/showing it until a current read.
        current = phase == 'needs_input' if notice.get('kind') == 'needs_input' else phase in FINISHED
        if not current:
            return False
        not_before = notice.get('notBefore')
        return None if isinstance(not_before, (int, float)) and self.clock() < not_before else True

    def prune_pending(self, phases):
        """Called under the push lock. A resumed run invalidates its queued old alert."""
        removed = set()
        for identifier, notices in list(self.pending.items()):
            fresh = self._fresh(notices)
            removed.update(item['tag'] for item in fresh if self.notice_current(item, phases) is False)
            self.pending[identifier] = [item for item in fresh if self.notice_current(item, phases) is not False]
        return removed

    def acknowledge(self, data):
        if (not isinstance(data, dict) or set(data) != {"id", "notices"}
                or not isinstance(data["id"], str) or not re.fullmatch(r"[a-f0-9]{32}", data["id"])
                or not isinstance(data["notices"], list) or len(data["notices"]) > MAX_PENDING
                or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value) for value in data["notices"])):
            raise ValueError("확인할 알림 정보가 올바르지 않습니다.")
        identifier, acknowledged = data["id"], set(data["notices"])
        with self.lock:
            before = self.pending.get(identifier, [])
            remaining = [item for item in before if item.get("noticeId") not in acknowledged]
            self.pending[identifier] = remaining
            try:
                self._save_seen(int(self.clock()), required=True)
            except OSError:
                self.pending[identifier] = before
                raise
            return {"ok": True, "acknowledged": len(before) - len(remaining)}

    def test(self, data):
        if not self.enabled:
            raise RuntimeError(DISABLED)
        endpoint = data.get("endpoint") if isinstance(data, dict) else None
        identifier = subscription_id(endpoint) if isinstance(endpoint, str) else None
        with self.lock:
            target = next((row for row in self.subscriptions if row["id"] == identifier), None)
        if target is None:
            raise ValueError("이 기기는 알림을 받도록 등록되어 있지 않습니다. 알림을 다시 켜 주세요.")
        notice = {"title": "알림 테스트", "body": "이 기기에서 알림을 받을 수 있어요.",
                  "tag": "notice-test", "url": "/", "createdAt": int(self.clock())}
        self._queue([target], notice)
        status = self._send(target, ttl=300, urgency="high")
        if status not in (200, 201, 202):
            raise RuntimeError("알림 서비스가 테스트 알림을 받지 않았습니다(%s)." % status)
        return {"ok": True}

    # ---------- watching ----------
    def start(self):
        if self.thread is not None:
            return
        self.board.add_listener(self.changed)
        self.thread = threading.Thread(target=self.run, daemon=True, name="board-push")
        self.thread.start()
        if self.woni:
            self.woni_thread = threading.Thread(target=self.run_woni, daemon=True, name="woni-push")
            self.woni_thread.start()
            self.woni_wake.set()

    def changed(self, *_):
        self.wake.set()

    def close(self):
        self.closed = True
        self.wake.set()
        self.woni_wake.set()
        try:
            self.board.remove_listener(self.changed)
        except ValueError:
            pass

    def run(self):
        while not self.closed:
            self.wake.wait(TICK)
            self.wake.clear()
            if self.closed:
                return
            try:
                self.step()
            except Exception as exc:  # noqa: BLE001 - the watcher must survive one bad round
                sys.stderr.write("%s: 알림 상태 확인 실패 (%s)\n" % (self.log_prefix, type(exc).__name__))

    def run_woni(self):
        while not self.closed:
            self.woni_wake.wait(TICK)
            self.woni_wake.clear()
            if self.closed:
                return
            try:
                self.woni_step()
            except Exception as exc:  # 원이 연결 실패가 세션 알림 처리를 막지 않는다.
                sys.stderr.write("%s: 원이 알림 확인 실패 (%s)\n" % (self.log_prefix, type(exc).__name__))

    def woni_step(self):
        with self.lock:
            if not self.enabled or not self.woni or not self.subscriptions:
                return 0
        data = self.woni()
        if self.closed:
            return 0
        if not isinstance(data, dict) or not data.get("enabled") or not isinstance(data.get("chats"), list):
            return 0
        now = int(self.clock())
        with self.lock:
            targets = list(self.subscriptions)
            if not targets:
                return 0
            baseline = self.woni_seen.get("baselineAt")
            if not isinstance(baseline, (int, float)):
                baseline = None
            known = self.woni_seen.get("chats", {})
            if not isinstance(known, dict):
                known = {}
            events, changed = [], baseline is None
            for chat in data["chats"]:
                if not isinstance(chat, dict):
                    continue
                identifier = chat.get("id")
                if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identifier):
                    continue
                previous = known.get(identifier, {})
                if not isinstance(previous, dict):
                    previous = {}
                finished = chat.get("finishedAt")
                complete = (chat.get("status") == "complete" and bool(chat.get("answer")) and chat.get("kind") != "alert"
                            and isinstance(finished, (int, float)))
                recent = isinstance(finished, (int, float)) and now - PENDING_TTL <= finished <= now + 60
                if baseline is not None and complete and not previous.get("complete") and recent and (previous or finished >= baseline):
                    notice = {"title": "원이 답변 도착", "body": "답변이 도착했어요. 눌러서 확인해 주세요.",
                              "tag": "woni:" + identifier, "url": "/?woni=" + identifier,
                              "kind": "woni_reply", "createdAt": now}
                    self._queue(targets, notice, persist=False)
                    events.append(identifier)
                seen_at = previous.get("seenAt")
                if previous.get("complete") != complete or not isinstance(seen_at, (int, float)) or now - seen_at >= 3600:
                    known[identifier] = {"complete": complete, "seenAt": now}
                    changed = True
            before_prune = len(known)
            known = {key: value for key, value in known.items() if isinstance(value, dict) and isinstance(value.get("seenAt"), (int, float)) and now - value["seenAt"] <= SEEN_TTL}
            changed = changed or len(known) != before_prune
            self.woni_seen = {"baselineAt": baseline if isinstance(baseline, (int, float)) else now, "chats": known}
            if changed or events:
                self._save_seen(now)
        if events:
            statuses = [self._send(target, ttl=3600, urgency="normal") for target in targets]
            sys.stderr.write("%s: 원이 답변 알림 %d건 · 기기 %d대 중 %d대 전달\n" %
                             (self.log_prefix, len(events), len(targets), sum(status in (200, 201, 202) for status in statuses)))
        return len(events)

    def step(self):
        with self.lock:
            active = bool(self.subscriptions)
        if not active:
            return []
        now = self.monotonic()
        if now - self.last_poll >= getattr(self.board, "interval", 120):
            self.last_poll = now
            try:
                self.board.request_refresh()
            except (ValueError, RuntimeError):
                pass
        snapshot = self.labels(self.sessions())
        with self.lock:
            events = self.observe(snapshot, persist=False)
            removed = self.prune_pending(self.current_phases(snapshot))
            targets = list(self.subscriptions)
            for event in events:
                self._queue(targets, self.notice(event), persist=False)
            if events or self.observation_changed or removed:
                self._save_seen(int(self.clock()))
        if events:
            self.notify(events, queued=True, targets=targets)
        self.retry()
        return events

    def retry(self):
        """Wake again a device whose last wake-up failed for a passing reason (network, 429,
        5xx) while its notices still wait; a refusal like 400 or 403 waits for the next alert."""
        now = self.monotonic()
        phases = self.current_phases()
        with self.lock:
            if self.prune_pending(phases):
                self._save_seen(int(self.clock()))
            for identifier in list(self.pending):
                self.pending[identifier] = self._fresh(self.pending[identifier])
            due = []
            for target in self.subscriptions:
                failed = self.failed.get(target["id"])
                if not any(self.notice_current(item, phases) is True for item in self.pending.get(target["id"], [])):
                    continue
                if not failed:
                    if self.clock() - self.last_wake.get(target["id"], 0) >= ACK_RETRY:
                        due.append(target)
                    continue
                if not failed[1] or failed[2] > RETRY_LIMIT:
                    continue
                if now >= max(self.retry_after.get(target["id"], 0), failed[0] + RETRY * 2 ** (failed[2] - 1)):
                    due.append(target)
            urgent = {target["id"]: any(item.get("kind") == "needs_input" for item in self.pending[target["id"]])
                      for target in due}
        for target in due:
            self._send(target, ttl=86400 if urgent[target["id"]] else 3600,
                       urgency="high" if urgent[target["id"]] else "normal")

    def observe(self, snapshot, persist=True):
        """Phase transitions worth an alert since the last look; records every row seen."""
        now = int(self.clock())
        events, changed = [], False
        phases = self.current_phases(snapshot)
        for host in snapshot.get("hosts") or []:
            if not host.get("ok") or not isinstance(host.get("data"), dict):
                continue
            known_host = host["name"] in self.observed_hosts
            for agent in ("codex", "claude"):
                for row in host["data"].get(agent) or []:
                    identifier = row.get("id") if isinstance(row, dict) else None
                    if isinstance(row, dict) and not identifier and agent == "claude":
                        # A Claude row listed without an id, keyed as the list keys it (web/app.js).
                        identifier = "~{}:{}:{}:{}".format(*("" if row.get(name) is None else row[name]
                                                              for name in ("pid", "sessionId", "cwd", "startedAt")))
                    if not identifier:
                        continue
                    key = "|".join([host["name"], agent, row.get("home") or "", str(identifier)])
                    phase = phases.get('session:' + key, 'unknown')
                    previous = self.seen.get(key)
                    # An ACP chat is listed under its own row until the native one appears (a Claude row's id
                    # differs): the conversation, not the row, was already seen, so it asks once.
                    alias = "acp|" + row["acp"]["key"] if isinstance(row.get("acp"), dict) and row["acp"].get("key") else None
                    if previous is None and alias:
                        previous = self.seen.get(alias)
                    previous = previous if isinstance(previous, dict) else None
                    if phase == "unknown":
                        # An unreadable runtime says nothing new: the last known phase stays.
                        if previous is not None:
                            self.seen[key] = {**previous, "seenAt": now}
                        continue
                    working_since = now
                    if previous is not None and previous.get("phase") == "working":
                        working_since = previous.get("workingSince") or now
                    record = {"phase": phase, "seenAt": now}
                    if phase == "working":
                        record["workingSince"] = working_since
                    changed = changed or previous is None or previous.get("phase") != phase
                    self.seen[key] = record
                    if alias:
                        self.seen[alias] = record
                    updated = row.get("updatedAt")
                    updated = updated if isinstance(updated, (int, float)) and not isinstance(updated, bool) else None
                    kind = None
                    if previous is None:
                        # New since this process last looked at the host: a session that
                        # started and asked between two looks (the first look is a baseline).
                        started = row.get("startedAt") if isinstance(row.get("startedAt"), (int, float)) else updated
                        if known_host and phase == "needs_input" and started is not None and now - started <= FRESH:
                            kind = "needs_input"
                    elif previous.get("phase") != phase:
                        if phase == "needs_input":
                            kind = "needs_input"
                        elif previous.get("phase") == "working" and phase in FINISHED:
                            # The work ended at the row's last update, not when it was looked at.
                            end = min(now, int(updated)) if updated is not None else now
                            if end - working_since >= MIN_WORK:
                                kind = "finished"
                    if (kind is None or row.get("executionMode") == "one-shot"
                            or (agent == "codex" and row.get("source") == "exec")
                            or (updated is not None and now - updated > FRESH)):
                        continue
                    if self.classify(host, {**row, "agent": agent}) != "general":
                        continue
                    events.append({"kind": kind, "key": key, "host": host, "row": {**row, "agent": agent}})
            self.observed_hosts.add(host["name"])
        self.observation_changed = changed
        if persist and (changed or len(self.seen) > SEEN_LIMIT):
            self._save_seen(now)
        return events

    def _save_seen(self, now, required=False):
        rows = {key: value for key, value in self.seen.items()
                if isinstance(value, dict) and now - (value.get("seenAt") or 0) <= SEEN_TTL}
        if len(rows) > SEEN_LIMIT:
            rows = dict(sorted(rows.items(), key=lambda item: item[1].get("seenAt") or 0)[-SEEN_LIMIT:])
        self.seen = rows
        registered = {item["id"] for item in self.subscriptions}
        if not registered:
            self.woni_seen = {}
        self.pending = {key: self._fresh(value) for key, value in self.pending.items() if key in registered and self._fresh(value)}
        self.last_wake = {key: value for key, value in self.last_wake.items() if key in self.pending}
        try:
            write_private(self.directory / "seen.json", {"version": 2, "seen": rows, "pending": self.pending, "wake": self.last_wake,
                                                         "woni": self.woni_seen})
        except OSError:
            sys.stderr.write("%s: 알림 상태 기록 저장 실패\n" % self.log_prefix)
            if required:
                raise

    # ---------- sending ----------
    def notice(self, event):
        row, host = event["row"], event["host"]
        title = str(row.get("displayTitle") or row.get("title") or "제목 없는 세션")[:120]
        state = "답이 필요해요" if event["kind"] == "needs_input" else "응답이 끝났어요"
        where = " · ".join(part for part in (host.get("label") or host.get("name"), AGENTS.get(row["agent"])) if part)
        snippet = re.sub(r"\s+", " ", str(row.get("snippet") or "")).strip()
        body = state + (" · " + where if where else "") + ("\n" + snippet[:140] if snippet else "")
        return {"title": title, "body": body, "tag": "session:" + event["key"],
                "url": "/?session=" + quote(event["key"], safe=""), "kind": event["kind"],
                **({'notBefore': int(self.clock()) + FINISH_SETTLE} if event['kind'] == 'finished' else {}),
                "createdAt": int(self.clock())}

    def notify(self, events, queued=False, targets=None):
        """Queue every alert of one round, then wake each browser once: its service worker
        reads them all, so a second push never finds an empty queue. Each round is logged."""
        if not queued:
            with self.lock:
                targets = list(self.subscriptions)
                for event in events:
                    self._queue(targets, self.notice(event), persist=False)
                self._save_seen(int(self.clock()))
        urgent = any(event["kind"] == "needs_input" for event in events)
        phases = self.current_phases()
        statuses = [self._send(target, ttl=86400 if urgent else 3600, urgency="high" if urgent else "normal")
                    for target in targets if any(self.notice_current(item, phases) is True
                                                for item in self.pending.get(target['id'], []))] if events else []
        delivered = sum(status in (200, 201, 202) for status in statuses)
        sys.stderr.write("%s: 알림 %d건(답 필요 %d) · 기기 %d대 중 %d대 전달\n" % (
            self.log_prefix, len(events), sum(event["kind"] == "needs_input" for event in events),
            len(targets), delivered))

    def _queue(self, targets, notice, persist=True):
        notice = {**notice, "noticeId": secrets.token_hex(16), "createdAt": notice.get("createdAt", int(self.clock()))}
        with self.lock:
            for target in targets:
                queue = self.pending.setdefault(target["id"], [])
                queue[:] = [item for item in self._fresh(queue) if item.get("tag") != notice["tag"]][-(MAX_PENDING - 1):]
                queue.append(dict(notice))
            if persist:
                self._save_seen(int(self.clock()))

    def _fresh(self, items):
        now = int(self.clock())
        return [item for item in items if isinstance(item, dict) and isinstance(item.get("createdAt"), (int, float))
                and 0 <= now - item["createdAt"] <= PENDING_TTL and isinstance(item.get("title"), str)
                and isinstance(item.get("tag"), str) and isinstance(item.get("noticeId"), str)
                and re.fullmatch(r"[a-f0-9]{32}", item["noticeId"])]

    def _send(self, target, ttl, urgency):
        """One device's wake-up; whatever goes wrong stays with this device."""
        identifier = target["id"]
        if self.retry_after.get(identifier, 0) > self.monotonic():
            return 429
        with self.lock:
            self.last_wake[identifier] = int(self.clock())
            self._save_seen(int(self.clock()))
        try:
            headers = {"TTL": str(ttl), "Urgency": urgency, "Content-Length": "0",
                       "Authorization": self.vapid.authorization(target["endpoint"])}
            status, response_headers, body = self.sender(target["endpoint"], headers)
        except Exception as exc:  # noqa: BLE001 - one device must never stop the others
            # A network or protocol error passes; a local one (signing) would only repeat.
            self._fail(identifier, isinstance(exc, (OSError, http.client.HTTPException)))
            self._report(identifier, "network", type(exc).__name__)
            return 0
        try:
            if status in (200, 201, 202):
                self.failed.pop(identifier, None)
            elif status in (404, 410):
                with self.lock:
                    self._save_subscriptions([row for row in self.subscriptions if row["id"] != identifier])
                    self.pending.pop(identifier, None)
                    self.failed.pop(identifier, None)
            elif status == 429:
                try:
                    delay = min(max(int(response_headers.get("Retry-After", "60")), 30), 3600)
                except (ValueError, TypeError):
                    delay = 60
                self.retry_after[identifier] = self.monotonic() + delay
                self._fail(identifier, True)
            else:
                self._fail(identifier, status >= 500)
                reason = body.decode("utf-8", "replace")[:160] if isinstance(body, bytes) else ""
                self._report(identifier, status, re.sub(r"\s+", " ", reason))
        except Exception as exc:  # noqa: BLE001
            self._report(identifier, "local", type(exc).__name__)
        return status

    def _fail(self, identifier, passing):
        """(when, whether it may pass, how many times in a row)."""
        count = (self.failed.get(identifier) or (0, False, 0))[2] + 1
        self.failed[identifier] = (self.monotonic(), passing, count)

    def _report(self, identifier, status, reason):
        mark = (identifier, status)
        if mark in self.reported:
            return
        self.reported.add(mark)
        sys.stderr.write("%s: 알림 서비스 응답 %s %s\n" % (self.log_prefix, status, reason))
