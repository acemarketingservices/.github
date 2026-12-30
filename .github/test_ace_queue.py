"""Replay the GitHub priority log and the checks/merge gates without network calls."""
import contextlib
import datetime as dt
import io
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
with patch.dict(os.environ, GITHUB_REPOSITORY='sample/example', ACE_QUEUE_OWNERS='11,22'):
    import ace_queue as policy


NOW = dt.datetime(2026, 12, 30, 12, tzinfo=dt.timezone.utc)
FIRST, SECOND = 11, 22
REPO = 'sample/example'


def run(number, actor=FIRST, command='claim 11', **fields):
    return {'id': 100 + number, 'run_number': number, 'actor': {'id': actor},
            'path': '.github/workflows/ace-queue.yml', 'head_branch': 'main',
            'event': 'workflow_dispatch', 'display_title': f'Ace Queue {command}',
            'run_attempt': 1, 'created_at': '2026-12-30T11:59:00Z', 'conclusion': 'success',
            **fields}


def pull(actor=FIRST, **fields):
    return {'state': 'open', 'draft': False, 'user': {'id': actor},
            'head': {'repo': {'full_name': REPO}},
            'base': {'ref': 'main', 'repo': {'full_name': REPO}}, **fields}


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.api = self.enterContext(patch.object(policy, 'api'))
        self.enterContext(patch.object(policy, 'utcnow', return_value=NOW))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_latest_successful_dispatch_wins_in_either_direction(self):
        for first, second in ((FIRST, SECOND), (SECOND, FIRST)):
            with self.subTest(second=second):
                runs = [run(2, second, 'claim 22'), run(1, first), run(3, first, 'status 0')]
                winner = policy.latest(runs, NOW)
                self.assertEqual((winner.actor_id, winner.pr, winner.run_id), (second, 22, 102))
                self.assertEqual(policy.latest(reversed(runs), NOW), winner)

    def test_only_explicit_valid_main_dispatches_count(self):
        old = run(1)
        for newer in (run(2, 999), run(2, conclusion=None), run(2, conclusion='failure'),
                      run(2, path='.github/workflows/checks.yml'), run(2, head_branch='other'),
                      run(2, event='push'), run(2, command='claim 0'), run(2, command='claim 22 extra')):
            with self.subTest(newer=newer):
                self.assertEqual(policy.latest([old, newer], NOW).run_id, 101)

    def test_claim_is_authorized_while_the_receipt_is_still_queued(self):
        runs = [run(1), run(2, SECOND, 'claim 22', status='queued', conclusion=None)]
        self.api.return_value = pull(SECOND)
        self.assertEqual(policy.latest(runs, NOW).pr, 22)
        self.api.return_value = pull(FIRST)
        self.assertEqual(policy.latest(runs, NOW).pr, 11)

    def test_finish_requires_current_owner_and_exact_run_and_never_restores_a_loser(self):
        runs = [run(1), run(2, SECOND, 'claim 22'), run(3, FIRST, 'finish 101'),
                run(4, FIRST, 'finish 102'), run(5, SECOND, 'finish 22')]
        self.assertEqual(policy.latest(runs, NOW).run_id, 102)
        self.assertIsNone(policy.latest(runs + [run(6, SECOND, 'finish 102')], NOW))

    def test_old_finish_does_not_cancel_same_owner_renewal(self):
        runs = [run(1), run(2), run(3, FIRST, 'finish 101')]
        self.assertEqual(policy.latest(runs, NOW).run_id, 102)

    def test_reruns_keep_first_conclusion_and_original_expiry(self):
        rerun = run(2, SECOND, 'claim 22', run_attempt=3, conclusion='failure',
                    created_at='2026-12-30T11:15:01Z')
        self.api.return_value = {'conclusion': 'success'}
        self.assertEqual(policy.latest([rerun], NOW).expires, NOW + dt.timedelta(seconds=1))
        self.api.assert_called_once_with(f'repos/{REPO}/actions/runs/102/attempts/1')
        self.assertIsNone(policy.latest([rerun], NOW + dt.timedelta(seconds=1)))
        self.api.return_value = {'conclusion': 'failure'}
        self.assertEqual(policy.latest([run(1), dict(rerun, conclusion='success')], NOW).run_id, 101)

    def test_recent_reads_every_page_and_deduplicates_overlaps(self):
        self.api.return_value = [{'total_count': 2, 'workflow_runs': [run(1)]},
                                 {'total_count': 2, 'workflow_runs': [run(1), run(2)]}]
        self.assertCountEqual([row['id'] for row in policy.recent(NOW)], [101, 102])
        path, *args = self.api.call_args.args
        self.assertIn('created=%3E%3D2026-12-30T11%3A15%3A00Z', path)
        self.assertIn('--paginate', args)
        self.assertIn('--slurp', args)

    def test_incomplete_history_must_not_look_like_an_empty_line(self):
        for pages in ([], [{'total_count': 2, 'workflow_runs': [run(1), run(1)]}]):
            self.api.return_value = pages
            with self.assertRaises(RuntimeError):
                policy.recent(NOW)
        self.api.return_value = [{'total_count': 0, 'workflow_runs': []}]
        self.assertIsNone(policy.active())

    def test_close_or_loss_of_eligibility_ends_priority_without_restoring_old_claim(self):
        with patch.object(policy, 'recent', return_value=[run(1, SECOND), run(2)]):
            self.api.return_value = pull()
            self.assertEqual(policy.active().run_id, 102)
            self.api.assert_called_once_with(f'repos/{REPO}/pulls/11')
            for pr in (pull(state='closed'), pull(SECOND), pull(head={'repo': None}),
                       pull(head={'repo': {'full_name': 'other/fork'}}),
                       pull(base={'ref': 'branch', 'repo': {'full_name': REPO}}),
                       pull(base={'ref': 'main', 'repo': {'full_name': 'other/repository'}})):
                self.api.return_value = pr
                self.assertIsNone(policy.active())

    def test_reopened_or_withdrawn_change_does_not_reclaim_priority(self):
        for event in ('closed', 'converted_to_draft', 'ready_for_review'):
            with patch.object(policy, 'recent', return_value=[run(1)]):
                self.api.side_effect = [pull(updated_at='2026-12-30T12:00:00Z'),
                                        [[], [{'event': event, 'created_at': '2026-12-30T11:59:30Z'}]]]
                self.assertEqual(policy.active() is None, event != 'ready_for_review')

    def test_record_accepts_only_owners_and_their_own_open_change(self):
        for actor in (SECOND, FIRST):
            with patch.dict(os.environ, GITHUB_ACTOR_ID=str(actor)):
                self.api.return_value = pull(actor, draft=True)
                policy.record('claim', '11')
                for pr in (pull(999), pull(actor, state='closed')):
                    self.api.return_value = pr
                    with self.assertRaises(ValueError):
                        policy.record('claim', '11')
        self.api.reset_mock()
        for actor, target in ((999, '11'), (FIRST, '-1'), (SECOND, '11/merge'), (FIRST, '0')):
            with patch.dict(os.environ, GITHUB_ACTOR_ID=str(actor)), self.assertRaises(ValueError):
                policy.record('claim', target)
        self.api.assert_not_called()

    def test_record_rejects_stale_finish_even_from_the_same_account(self):
        with patch.object(policy, 'active', return_value=policy.latest([run(2)], NOW)) as current:
            with patch.dict(os.environ, GITHUB_ACTOR_ID=str(FIRST)):
                policy.record('finish', '102')
                with self.assertRaises(ValueError):
                    policy.record('finish', '101')
            with patch.dict(os.environ, GITHUB_ACTOR_ID=str(SECOND)), self.assertRaises(ValueError):
                policy.record('finish', '102')
            current.return_value = None
            with patch.dict(os.environ, GITHUB_ACTOR_ID=str(FIRST)), self.assertRaises(ValueError):
                policy.record('finish', '102')



class WaitTest(unittest.TestCase):
    def test_takeover_and_timeout(self):
        other = policy.latest([run(1, SECOND, 'claim 22')], NOW)
        mine = policy.latest([run(2)], NOW)
        with patch.dict(os.environ, CHECKED_HEAD=''), patch.object(policy, 'active') as active:
            sleeps = []
            active.side_effect = [other, mine]
            policy.wait(11, clock=lambda: sum(sleeps), sleep=sleeps.append)
            self.assertEqual(sleeps, [policy.POLL])
            active.side_effect = None
            active.return_value = other
            with self.assertRaises(RuntimeError), contextlib.redirect_stdout(io.StringIO()):
                policy.wait(11, clock=lambda: sum(sleeps), sleep=sleeps.append)

    def test_stop_on_stale_heads_and_missing_data(self):
        with patch.dict(os.environ, CHECKED_HEAD='original'), patch.object(policy, 'api') as api:
            api.return_value = pull(head={'sha':'changed'})
            with self.assertRaises(SystemExit):
                policy.wait(11)
            api.side_effect = RuntimeError('unavailable')
            with self.assertRaises(RuntimeError):
                policy.wait(11, sleep=lambda _: None)

    def test_status_never_writes(self):
        with patch.object(policy, 'active', return_value=None), patch.object(policy, 'api') as api:
            self.assertEqual(policy.command_line(['status']), 0)
            api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
