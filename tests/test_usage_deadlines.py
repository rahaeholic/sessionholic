"""Things that end on a day: what is left, when to say so, and nothing once they are over."""
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import usage_deadlines as ud

WEEKLY = {'account': 'a', 'kind': 'reset', 'name': '쿠폰', 'count': 1, 'until': '2026-12-25T16:59:00+09:00', 'useBelow': 5}
OTHER = {'account': 'b', 'kind': 'reset', 'name': '쿠폰', 'count': 1, 'until': '2026-12-25T16:59:00+09:00', 'remindFrom': '2026-12-25T12:00:00+09:00', 'note': '확인 전'}
CREDITS = {'account': 'c', 'kind': 'credits', 'name': '무료 크레딧', 'until': '2026-12-31T23:59:59+09:00'}
FAR = {'account': 'a', 'kind': 'reset', 'name': '먼 쿠폰', 'count': 2, 'until': '2027-03-09T23:59:59+09:00'}


def at(text):
    return datetime.fromisoformat(text + '+09:00').timestamp()


class Deadlines(unittest.TestCase):
    def show(self, now, left=18, status='ready', credits='3,492', rows=(WEEKLY, OTHER, CREDITS, FAR), resets='2026-12-27T00:00:00Z'):
        cards = [{'id': i, 'name': i.upper(), 'status': status, 'credits': credits, 'weekly': {'remaining': left, 'resetsAt': resets}} for i in 'abc']
        return ud.public([ud.entry(row) for row in rows], cards, at(now))

    def test_what_is_left_and_until_when(self):
        out = self.show('2026-12-23T15:00:00')
        self.assertEqual([row['text'] for row in out], ['A: 쿠폰 1개, 12/25(금) 16:59까지 써야 해요.', 'B: 쿠폰 1개, 12/25(금) 16:59까지 써야 해요.',
                                                        'C: 무료 크레딧 3,492, 12/31(목)까지 써야 해요.', 'A: 먼 쿠폰 2개, 3/9(화)까지 써야 해요.'])
        self.assertEqual([(row['alert'], row['soon']) for row in out], [(None, True)] * 3 + [(None, False)])
        self.assertEqual((out[1]['note'], out[0]['until']), ('확인 전', '2026-12-25T16:59:00+09:00'))

    def test_use_it_now_only_under_the_limit_and_on_a_fresh_value(self):
        self.assertIsNone(self.show('2026-12-23T15:00:00', left=5)[0]['alert'])
        out = self.show('2026-12-23T15:00:00', left=4)[0]
        self.assertEqual((out['alert'], out['text']), ('now', 'A: 지금 쿠폰 쓰기. 주간 4% 남았고 12/25(금) 16:59까지예요.'))
        self.assertIsNone(self.show('2026-12-23T15:00:00', left=4, status='stale')[0]['alert'])
        self.assertIsNone(self.show('2026-12-23T15:00:00', left=4, resets='2026-12-23T01:00:00Z')[0]['alert'], 'that week is over')

    def test_the_reminder_starts_at_its_time(self):
        self.assertFalse([row for row in self.show('2026-12-25T11:59:00', rows=(OTHER,)) if row['alert']])
        out = self.show('2026-12-25T12:00:00', rows=(OTHER,))
        self.assertEqual((out[0]['account'], out[0]['alert'], out[0]['text']), ('b', 'remind', 'B: 오늘 16:59 전에 쿠폰 쓰기.'))

    def test_a_reset_is_told_in_its_last_day_whatever_is_left(self):
        self.assertIsNone(self.show('2026-12-24T16:58:00', left=90)[0]['alert'])
        out = self.show('2026-12-24T16:59:00', left=90)
        self.assertEqual((out[0]['account'], out[0]['alert'], out[0]['text']), ('a', 'remind', 'A: 12/25(금) 16:59 전에 쿠폰 쓰기.'))
        self.assertIsNone(out[1]['alert'], 'an entry with its own time waits for it')
        self.assertFalse([row for row in self.show('2026-12-31T12:00:00') if row['alert']], 'credits are not a coupon')

    def test_a_jump_outside_the_reset_time_means_the_weekly_one_was_used(self):
        weekly = {**WEEKLY, 'limit': 'weekly', 'countedAt': '2026-12-23T15:00:00+09:00'}
        card = [{'id': 'a', 'name': 'A', 'status': 'ready', 'credits': None, 'weekly': {'remaining': 99, 'resetsAt': '2026-12-30T00:00:00Z'}}]
        def names(*values, count=1, reset='2026-12-27T09:00:00'):
            rows = [{'at': at(when), 'weekly': left, 'reset': at(reset)} for when, left in values]
            return [(r['name'], r['left']) for r in ud.public([ud.entry(row) for row in ({**weekly, 'count': count}, FAR)], card, at('2026-12-24T12:00:00'), {'a': rows})]
        kept, gone = [('쿠폰', '1개'), ('먼 쿠폰', '2개')], [('먼 쿠폰', '2개')]
        self.assertEqual(names(('2026-12-24T01:00:00', 4), ('2026-12-24T01:10:00', 100)), gone, 'only the weekly one')
        self.assertEqual(names(('2026-12-24T01:00:00', 4), ('2026-12-24T01:10:00', 100), count=2), kept)
        self.assertEqual(names(('2026-12-24T01:00:00', 40), ('2026-12-24T01:10:00', 100)), kept, 'not more than 60')
        self.assertEqual(names(('2026-12-24T07:50:00', 4), ('2026-12-24T08:05:00', 100), reset='2026-12-24T08:00:00'), kept, 'its own reset')
        self.assertEqual(names(('2026-12-22T01:00:00', 4), ('2026-12-22T01:10:00', 100)), kept, 'before it was counted')
        self.assertIsNone(ud.entry({**WEEKLY, 'limit': 'weekly'}), 'needs to say when it was counted')

    def screen(self, now, items, left=89, rows=(), status='ready', read='2026-12-24T14:00:00', state='save', resets='2026-12-30T23:00:00Z'):
        """What one card says with these resets read from its screen."""
        card = {'id': 'a', 'name': 'A', 'status': status, 'credits': None, 'state': state, 'runsOutAt': None,
                'weekly': {'remaining': left, 'resetsAt': resets}, 'freeCredit': {'at': at(read), 'screen': {'resets': items}}}
        seen = [{'at': at(when), 'weekly': value, 'reset': at('2026-12-31T08:00:00')} for when, value in rows]
        out = ud.public(ud.with_screen([], [card]), [card], at(now), {'a': seen})
        ud.first([card], out, at(now))
        return card['state'], (card.get('useFirst') or {}).get('until')

    def test_a_reset_that_ends_before_the_limits_own_goes_first(self):
        end = '2026-12-25T16:59:00+09:00'
        weekly, whole, fable = ({'type': kind, 'count': 1, 'until': end} for kind in ('weekly', 'all', 'fable'))
        now = '2026-12-24T14:15:00'
        self.assertEqual(self.screen(now, [weekly]), ('gain', end))
        self.assertEqual(self.screen(now, [whole], state='runout'), ('gain', end), 'running out before it is the point')
        self.assertEqual(self.screen(now, [fable]), ('save', None), 'one model only')
        self.assertEqual(self.screen(now, []), ('save', None), 'used, and read since')
        self.assertEqual(self.screen('2026-12-25T16:59:00', [weekly]), ('save', None), 'over')
        self.assertEqual(self.screen(now, [weekly], resets='2026-12-25T01:00:00Z'), ('save', None), 'its own reset comes first')
        self.assertEqual(self.screen(now, [weekly], left=0, state='empty'), ('empty', None))
        self.assertEqual(self.screen(now, [weekly], status='stale', state=None), (None, None))
        self.assertEqual(self.screen(now, [weekly], read='2026-12-22T01:00:00'), ('gain', end), 'an old read stands until it ends')

    def test_a_pressed_reset_is_gone_before_the_screen_is_read_again(self):
        weekly = {'type': 'weekly', 'count': 1, 'until': '2026-12-25T16:59:00+09:00'}
        now, before = '2026-12-24T14:15:00', ('2026-12-24T14:05:00', 60)
        self.assertEqual(self.screen(now, [weekly], rows=(before, ('2026-12-24T14:10:00', 100))), ('save', None))
        self.assertEqual(self.screen(now, [weekly], rows=(before, ('2026-12-24T14:10:00', 62)))[0], 'gain', 'rounding')
        self.assertEqual(self.screen(now, [weekly], rows=(before, ('2026-12-24T14:10:00', 100)), read='2026-12-24T14:12:00')[0], 'gain', 'the later read knows')

    def test_over_or_used_up_is_gone(self):
        self.assertEqual([row['name'] for row in self.show('2026-12-25T16:59:00')], ['무료 크레딧', '먼 쿠폰'])
        self.assertEqual([row['name'] for row in self.show('2027-01-01T00:00:00')], ['먼 쿠폰'])
        self.assertEqual(self.show('2026-12-23T15:00:00', credits='0', rows=(CREDITS, {**WEEKLY, 'count': 0})), [])
        self.assertIn('못 읽음', self.show('2026-12-23T15:00:00', credits=None, rows=(CREDITS,))[0]['text'])
        self.assertEqual(self.show('2026-12-23T15:00:00', rows=({**WEEKLY, 'account': 'gone'},)), [])

    def test_the_file_is_read_every_time_and_unclear_lines_are_left_out(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'd.json')
            self.assertEqual(ud.load(path), ([], True))
            path.write_text(json.dumps([WEEKLY, {**WEEKLY, 'until': '2026-12-25T16:59:00'}, {**WEEKLY, 'count': 'x'}, {**WEEKLY, 'more': 1}, {**OTHER, 'remindFrom': 'soon'}]))
            rows, whole = ud.load(path)
            self.assertEqual((len(rows), whole), (1, False))
            path.write_text('{')
            self.assertEqual(ud.load(path), ([], False))

    def test_the_answer_only_gains_a_field(self):
        from test_usage import AccountCards
        case = AccountCards()
        with tempfile.TemporaryDirectory() as folder:
            before = case.meter(folder, case.answers()).snapshot(refresh=True)
            Path(folder, 'd.json').write_text(json.dumps([{**CREDITS, 'account': 'cx', 'until': '2030-01-01T00:00:00+09:00'}]))
            after = case.meter(folder, case.answers(), deadlinesFile=str(Path(folder, 'd.json'))).snapshot(refresh=True)
            self.assertEqual(([row['left'] for row in after.pop('deadlines')], after.pop('deadlinesReadable')), (['1,250'], True))
            self.assertEqual(after['alerts'], before['alerts'])
            self.assertEqual(set(after), set(before))


if __name__ == '__main__':
    unittest.main()
