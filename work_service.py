"""Work cards kept for a session's archive button (POST /api/session/archive)."""
from automatic_work import AutomaticWork


def identity(source):
    return (source.get("host"), source.get("agent"), source.get("home") or
            (".codex" if source.get("agent") == "codex" else ".claude"), source.get("id"))


class WorkService:
    """No model calls, native turns, conversation reads or threads: a card changes only when asked."""
    def __init__(self, board, state_dir, store=None):
        self.board = board
        self.store = store if store is not None else AutomaticWork(state_dir)

    def archive_session(self, source, archived=True):
        """Board-only organization: it never stops a native execution."""
        self.store.sync(self.board.snapshot())
        matches = [goal for goal in self.store.snapshot()["goals"]
                   if any(identity(ref) == identity(source) for ref in goal.get("sessions", []))]
        for goal in matches:
            self.store.archive(goal["id"], archived, "세션 작업 보관" if archived else "세션 작업 복원")
        return {"archived": archived, "changed": len(matches), "executionChanged": False}

    def link_sessions(self, source, target):
        return self.store.link_sessions(source, target)
