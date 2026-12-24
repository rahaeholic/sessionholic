"""What an account holds that ends on a day: a limit reset to press, credits to use up.

`usage.deadlinesFile` names a JSON list the owner keeps by hand. It is read again for every
answer, so an entry that was used is taken out without a restart:

    [{account: <card id>, kind: "reset" | "credits", name, until: ISO time with an offset,
      count, limit: "weekly", countedAt, useBelow, remindFrom, note}]

`credits` shows the card's own balance as what is left, `reset` its `count`. Nothing here presses
or spends anything. `alert` is "now" when the weekly limit is under `useBelow` percent and "remind"
from `remindFrom` on, or in a reset's last day without one. An entry is gone once `until` passes, or
with nothing left. A `limit: "weekly"` reset counts as used when the card's recorded weekly value
rose by more than USED_JUMP after `countedAt` and before the limit's own reset time. One read from
the account's screen counts as used on any clear rise (SCREEN_JUMP) after that read, until the next
read says; an older read still stands until then, as an unused reset is lost at `until`.

`first` marks a card whose weekly limit such a reset would refill, ending before the limit's own
reset: pressing it overwrites what is left, so that is worth using up first.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

KST = timezone(timedelta(hours=9))
SOON = 14 * 86400
LAST_DAY = timedelta(days=1)
USED_JUMP = 60
SCREEN_JUMP = 5
FIELDS = {"account", "kind", "name", "until", "count", "useBelow", "remindFrom", "note", "limit", "countedAt"}


def _time(value):
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return at if at.tzinfo else None
    except (AttributeError, ValueError):
        return None


def _number(value, low, high):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high


def entry(row):
    """The entry with its times parsed, or None when any of it is unclear."""
    if (not isinstance(row, dict) or set(row) - FIELDS or row.get("kind") not in ("reset", "credits")
            or any(not isinstance(row.get(key), str) or not 0 < len(row[key]) <= 60 for key in ("account", "name"))
            or not isinstance(row.get("note", ""), str) or len(row.get("note", "")) > 100
            or row["kind"] == "reset" and not (isinstance(row.get("count"), int) and _number(row["count"], 0, 99))
            or "useBelow" in row and not _number(row["useBelow"], 0, 100)):
        return None
    if "limit" in row and (row["limit"] != "weekly" or row["kind"] != "reset" or "countedAt" not in row):
        return None
    times = {key: _time(row.get(key)) for key in ("until", "remindFrom", "countedAt")}
    if times["until"] is None or any(key in row and at is None for key, at in times.items()):
        return None
    if row["kind"] == "reset" and times["remindFrom"] is None:
        times["remindFrom"] = times["until"] - LAST_DAY
    return {**row, **times}


def used(rows, since, jump=USED_JUMP):
    """How often the weekly value jumped up other than at its own reset (usage history rows)."""
    return sum(after["at"] > since and after["weekly"] - before["weekly"] > jump
               and bool(before.get("reset")) and after["at"] < before["reset"] - 600 for before, after in zip(rows, rows[1:]))


def refills_weekly(row):
    """Whether pressing this reset fills the whole weekly limit (not one model's share of it)."""
    if row["kind"] != "reset":
        return False
    kind = row.get("resetType") or row.get("limit")
    return kind in ("weekly", "all") if kind else "페이블" not in row["name"] and any(word in row["name"] for word in ("주간", "전체"))


def first(accounts, rows, now):
    """Set `useFirst` and the state "gain" on each card with such a reset (rows as `public` gives them)."""
    for card in accounts:
        weekly = card.get("weekly") or {}
        reset = _time(weekly.get("resetsAt"))
        if card["status"] != "ready" or not weekly.get("remaining") or not reset or reset.timestamp() <= now:
            continue
        row = next((r for r in rows if r["account"] == card["id"] and refills_weekly(r) and now < _time(r["until"]).timestamp() < reset.timestamp()), None)
        if row:
            card.update(state="gain", runsOutAt=None, useFirst={"name": row["name"], "until": row["until"]})


def load(path):
    """(entries, whether all of the file could be read)."""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], True
    except (OSError, ValueError):
        return [], False
    found = [entry(row) for row in rows] if isinstance(rows, list) and len(rows) <= 50 else [None]
    return [row for row in found if row], None not in found


def when(at):
    """12/25(금) 16:59; the last minute of a day is just the day."""
    at = at.astimezone(KST)
    day = f"{at.month}/{at.day}({'월화수목금토일'[at.weekday()]})"
    return day if (at.hour, at.minute) == (23, 59) else f"{day} {at:%H:%M}"



def with_screen(entries, accounts):
    """A complete screen replaces the account's configured resets, including zero."""
    out = list(entries)
    for card in accounts:
        benefit = card.get("apiCredit") or {}
        if benefit.get("left_usd") and benefit.get("expires_at"):
            row = entry(dict(account=card["id"], kind="credits", name="무료 크레딧", until=benefit["expires_at"]))
            if row:
                out.append({**row, "balance": f"${benefit['left_usd']:,.2f}", "screenAt": benefit["read_at"],
                            "source": "screen", "note": "이전 값" if benefit.get("old") else "화면 확인"})
        credit = card.get("freeCredit")
        if not credit:
            continue
        fallback = [r for r in out if r["account"] == card["id"] and r["kind"] == "reset"]
        out = [r for r in out if r not in fallback]
        items = credit.get("screen", {}).get("resets")
        if items is None or not credit.get("at"):
            out.extend({**r, "note": "화면 미확인", "source": "config"} for r in fallback)
            continue
        checked = datetime.fromtimestamp(credit["at"], KST)
        for item in items:
            name = {"weekly": "주간 초기화 쿠폰", "all": "전체 초기화", "fable": "페이블 초기화"}[item["type"]]
            row = entry(dict(account=card["id"], kind="reset", count=item["count"], name=name, until=item["until"]))
            if not row:
                continue
            for old in fallback:
                if old["name"] == name and old["until"] == row["until"]:
                    row.update({k: old[k] for k in ("useBelow", "remindFrom") if k in old})
            out.append({**row, "screenAt": checked.isoformat(), "source": "screen", "resetType": item["type"],
                        "note": f"{checked.month}/{checked.day} {checked:%H:%M} 화면 확인"})
    return out


def public(entries, accounts, now, history=None):
    cards, out = {card["id"]: card for card in accounts}, []
    for row in sorted(entries, key=lambda row: row["until"]):
        card, left_s = cards.get(row["account"]), row["until"].timestamp() - now
        if card is None or left_s <= 0:
            continue
        count = row.get("count", 0)
        if row.get("limit"):
            count = max(0, count - used((history or {}).get(row["account"], []), row["countedAt"].timestamp()))
        elif row.get("source") == "screen" and refills_weekly(row):
            count = max(0, count - used((history or {}).get(row["account"], []), _time(row["screenAt"]).timestamp(), SCREEN_JUMP))
        left = f"{count}개" if row["kind"] == "reset" else row.get("balance", card.get("credits"))
        if left in ("0개", "0"):
            continue
        weekly, alert = card.get("weekly") or {}, None
        fresh = card["status"] == "ready" and (_time(weekly.get("resetsAt")) or row["until"]).timestamp() > now
        percent = weekly.get("remaining") if fresh else None
        end = when(row["until"])
        if "balance" in row:
            text = f"{row['name']} 남은 {left} · {end} 만료"
        elif "useBelow" in row and percent is not None and percent < row["useBelow"]:
            alert = "now"
            text = f"지금 {row['name']} 쓰기. 주간 {percent}% 남았고 {end}까지예요."
        elif row["remindFrom"] and row["remindFrom"].timestamp() <= now:
            alert = "remind"
            today = row["until"].astimezone(KST).date() == datetime.fromtimestamp(now, KST).date()
            text = f"{'오늘 ' + format(row['until'].astimezone(KST), '%H:%M') if today else end} 전에 {row['name']} 쓰기."
        else:
            text = f"{row['name']} {left or '남은 양 못 읽음'}, {end}까지 써야 해요."
        out.append({**{k: row[k] for k in ("source", "screenAt", "resetType") if k in row},
                    "account": row["account"], "accountName": card["name"], "kind": row["kind"], "name": row["name"], "left": left,
                    "until": row["until"].astimezone(KST).isoformat(), "untilText": end, "note": row.get("note") or None,
                    "alert": alert, "soon": left_s <= SOON, "text": f"{card['name']}: {text}"})
    return sorted(out, key=lambda row: {"now": 0, "remind": 1}.get(row["alert"], 2))
