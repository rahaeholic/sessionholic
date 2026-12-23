"""Monthly API benefit. A separate helper verifies the current organization on both billing pages."""
from datetime import datetime, timezone
import json
import os

from usage_credit import CreditMeter, _amount, _epoch

INTERVAL = 6 * 3600
FIELDS = ("granted_usd", "used_usd", "left_usd", "other_usd")


def verified(data):
    if not isinstance(data, dict) or data.get("organization") != "Personal":
        return None
    amounts = {k: _amount(data.get(k)) for k in FIELDS}
    if None in amounts.values():
        return None
    if abs(amounts["granted_usd"] - amounts["used_usd"] - amounts["left_usd"]) > 0.005:
        return None
    try:
        expiry = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        if not expiry.tzinfo or not _epoch(data.get("read_at")):
            return None
        read = datetime.fromtimestamp(_epoch(data["read_at"]), timezone.utc)
        if expiry <= read:
            return None
    except (KeyError, AttributeError, ValueError, OverflowError, OSError):
        return None
    return dict(amounts, organization="Personal", expires_at=expiry.isoformat(), read_at=read.isoformat())


class ApiMeter(CreditMeter):
    def load(self):
        try:
            saved = json.loads(self.path.read_text()) if self.path else {}
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        self.status = "login_required"
        self.value = verified(saved)
        if type(saved.get("tried")) is int:
            self.tried = saved["tried"]
            self.status = saved.get("status") if saved.get("status") in (
                "login_required", "unavailable", "check_needed", "wrong_org", "google_blocked", "ready") else "unavailable"
            if self.status == "ready" and not self.value:
                self.status = "unavailable"

    def external_login(self):
        # A window opened before server startup may still own the WebKit store.
        if not self.path:
            return False
        marker = self.path.with_suffix(".login")
        try:
            pid = int(marker.read_text())
            if pid <= 1:
                return False
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            marker.unlink(missing_ok=True)
            self.tried = 0
        except (ValueError, OSError):
            pass
        return False

    def login(self):
        if not self.external_login():
            super().login()

    def wait(self):
        if self.external_login():
            return None
        return None if self.status in ("check_needed", "google_blocked", "wrong_org") else INTERVAL

    def take(self, data, mode):
        status = data.get("status")
        if status == "closed":
            return
        self.tried = int(self.clock())
        result = verified(data) if status == "ready" else None
        if result and _epoch(result["read_at"]) <= self.tried + 1:
            self.value, self.status = result, "ready"
        else:
            self.status = status if status in ("login_required", "check_needed", "wrong_org", "google_blocked") else "unavailable"

    def attach(self, card):
        with self.lock:
            now = self.clock()
            data = self.value if self.value and _epoch(self.value["expires_at"]) > now else None
            status = self.status
            if status == "ready" and not data:
                status = "unavailable"
            opening = self.busy == "login" or self.login_next or self.external_login()
            old = bool(data and (status != "ready" or now - _epoch(data["read_at"]) > INTERVAL + 120))
            card.update(apiCredit={**(data or {}), "status": status, "opening": opening, "old": old},
                        status="stale" if old else "ready" if data else "error",
                        at=int(_epoch(data["read_at"])) if data else None,
                        note={"login_required": "로그인 필요", "wrong_org": "Personal 조직 확인 필요",
                              "google_blocked": "Google 로그인 차단", "check_needed": "사람 확인 필요",
                              "unavailable": "무료 크레딧 화면 미확인", "ready": None}.get(status))
