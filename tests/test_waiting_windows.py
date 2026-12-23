"""Windows stopped on a trust or permission question; fake panes, no tmux, no real CLI."""
import threading
from types import SimpleNamespace
import unittest

import waiting_windows as ww

FOOT = "\n\n   enter to confirm · esc to cancel\n"
REPO = """
 Trust this repository?

 /srv/shop
 Opened from
 /srv/worktrees/0123456789/abcdefabcdefabcdef
 abcdef

 Files here can run code without asking.

 {no} No, exit
 {yes} Yes, I trust this repository
"""
FOLDER = """
 Accessing workspace:

 /srv/worktrees/api

 Quick safety check: is this a project you trust?
 ⚠ This folder configures hooks that can run commands without asking
 This folder is part of the repository at:
 /srv/api
 Saying yes trusts the repository.

 {no} No, exit
 {yes} Yes, I trust this folder and its repository
"""
MENU = """
 Bash command

   rm build.log

 Do you want to proceed?
 ❯ 1. Yes
   2. No

 Esc to cancel · Tab to amend
"""


def shown(text, yes=False):
    return text.format(no=" " if yes else "❯", yes="❯" if yes else " ") + FOOT


class Panes:
    """A TerminalManager's part this module uses; a key press changes the fake pane."""
    def __init__(self, **screens):
        self.lock = threading.RLock()
        self.screens, self.keys, self.closed, self.stuck = dict(screens), [], [], False
        self.terminals = {}
        for name in screens:
            self.add(name)

    def add(self, name, key="new-session:x", **metadata):
        self.terminals[name] = SimpleNamespace(alive=True, last_used_at=5, record={
            "id": name, "key": key, "closed": False, "metadata": {"host": "fixture", "title": "", "createdAt": 7, **metadata}})

    def capture(self, name, touch=True):
        assert touch is False, "a look is not a use"
        return self.screens[name]

    def send_keys(self, name, keys):
        self.keys.append((name, tuple(keys)))
        if keys == ["Down"] and not self.stuck:
            self.screens[name] = self.screens[name].replace("❯ No", "  No").replace("  Yes", "❯ Yes")
        elif keys == ["Enter"]:
            self.screens[name] = "Welcome"

    def close_terminal(self, name):
        self.closed.append(name)
        self.terminals[name].record["closed"] = True


class Flow:
    def __init__(self):
        self.kept = []

    def remember_recovery(self, row):
        self.kept.append(row["id"])

    def end_hold(self, row):
        self.kept.append("hold")


A, B, C = "a" * 32, "b" * 32, "c" * 32


class WaitingWindowsTest(unittest.TestCase):
    def build(self, board, own=None):
        self.board, self.own, self.flow = board, own, Flow()
        server = SimpleNamespace(terminals=board, workflow=self.flow)
        if own is not None:
            server.gideon_terminals = (own, self.flow, None)
        self.now = 0.0
        def sleep(seconds):
            self.now += seconds
        return ww.WaitingWindows(server, sleep=sleep, clock=lambda: self.now)

    def test_reads_the_folder_and_repository_a_narrow_screen_wrapped(self):
        asked = ww.trust_question(shown(REPO))
        self.assertEqual((asked["folder"], asked["repository"], asked["chosen"]),
                         ("/srv/worktrees/0123456789/abcdefabcdefabcdefabcdef", "/srv/shop", "no"))
        asked = ww.trust_question(shown(FOLDER))
        self.assertEqual((asked["folder"], asked["repository"], len(asked["warnings"])), ("/srv/worktrees/api", "/srv/api", 1))

    def test_the_cursor_does_not_change_the_question_but_the_folder_does(self):
        first = ww.trust_question(shown(REPO))["fingerprint"]
        self.assertEqual(first, ww.trust_question(shown(REPO, yes=True))["fingerprint"])
        self.assertNotEqual(first, ww.trust_question(shown(REPO.replace("/srv/shop", "/srv/other")))["fingerprint"])

    def test_only_a_question_that_ends_the_screen_counts(self):
        for screen in ("", "Trust this repository?", shown(REPO) + "\n> hello\n", shown(REPO).replace("❯", " "),
                       shown(REPO).replace("Yes, I trust this repository", "Yes, delete it"), shown(REPO).replace("/srv/shop", "shop")):
            self.assertIsNone(ww.trust_question(screen))
        self.assertIsNone(ww.menu_question("1. one\n2. two\n\n> typed"))
        self.assertEqual(ww.menu_question(MENU)["kind"], "permission")

    def test_lists_the_boards_and_the_private_windows_without_using_them(self):
        own = Panes(**{B: shown(FOLDER)})
        own.terminals[B].record["key"] = "gideon:one"
        windows = self.build(Panes(**{A: MENU, C: "idle"}), own).list()["windows"]
        self.assertEqual([(w["id"], w["kind"], w["board"], w["bot"]) for w in windows],
                         [(A, "permission", True, None), (B, "trust", False, "기디언")])
        self.assertEqual(self.board.keys + own.keys, [])

    def answer(self, windows, name, screen, **changes):
        asked = ww.trust_question(screen)
        return windows.act({"action": "trust", "id": name, "fingerprint": asked["fingerprint"], "folder": asked["folder"], **changes})

    def test_trust_moves_to_yes_looks_again_and_then_confirms(self):
        windows = self.build(Panes(**{A: shown(REPO), B: shown(FOLDER)}))
        self.assertEqual(self.answer(windows, A, shown(REPO)), {"status": "trusted"})
        self.assertEqual(self.board.keys, [(A, ("Down",)), (A, ("Enter",))])

    def test_a_changed_question_folder_or_window_gets_no_key(self):
        windows = self.build(Panes(**{A: shown(REPO), C: MENU}))
        with self.assertRaises(ww.Changed):
            self.answer(windows, A, shown(FOLDER))
        with self.assertRaises(ww.Changed):
            self.answer(windows, A, shown(REPO), folder="/srv/else")
        with self.assertRaises(ww.Changed):
            self.answer(windows, B, shown(REPO))
        with self.assertRaises(ww.Changed):  # A permission is never answered here.
            windows.act({"action": "trust", "id": C, "fingerprint": ww.menu_question(MENU)["fingerprint"], "folder": None})
        for bad in ({"action": "allow"}, {"id": "x"}, {"fingerprint": "x"}):
            with self.assertRaises(ValueError):
                self.answer(windows, A, shown(REPO), **bad)
        self.assertEqual(self.board.keys, [])

    def test_enter_is_not_sent_while_no_is_still_chosen(self):
        board = Panes(**{A: shown(REPO)})
        board.stuck = True
        with self.assertRaises(ww.Changed):
            self.answer(self.build(board), A, shown(REPO))
        self.assertEqual(board.keys, [(A, ("Down",))])

    def test_a_window_that_stays_on_the_question_is_unconfirmed_and_not_pressed_again(self):
        board = Panes(**{A: shown(REPO, yes=True)})
        board.send_keys = lambda name, keys: board.keys.append((name, tuple(keys)))
        self.assertEqual(self.answer(self.build(board), A, shown(REPO)), {"status": "unconfirmed"})
        self.assertEqual(board.keys, [(A, ("Enter",))])

    def test_close_ends_only_the_same_window_and_keeps_its_record(self):
        windows = self.build(Panes(**{A: MENU, B: MENU}))
        seen = ww.menu_question(MENU)["fingerprint"]
        self.assertEqual(windows.act({"action": "close", "id": A, "fingerprint": seen}), {"status": "closed"})
        self.assertEqual((self.board.closed, self.flow.kept), ([A], [A, "hold"]))
        self.board.screens[B] = "working"
        with self.assertRaises(ww.Changed):
            windows.act({"action": "close", "id": B, "fingerprint": seen})
        self.assertEqual(self.board.closed, [A])


if __name__ == "__main__":
    unittest.main()
