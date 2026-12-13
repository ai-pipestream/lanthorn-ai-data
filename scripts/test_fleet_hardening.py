"""Fleet recovery and save/restore failure paths."""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import maintain_fleet
from play_broker import Game


class Child:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


class FleetRecoveryTest(unittest.TestCase):
    def fixture(self, code):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        gid = 'game'
        base = root / 'play' / gid
        base.mkdir(parents=True)
        (root / 'runs').mkdir()
        control = root / 'control' / 'fleet'
        control.mkdir(parents=True)
        (base / 'manifest.json').write_text(json.dumps({'game_id': gid, 'session_id': 'old'}))
        (base / 'latest.json').write_text(json.dumps({'session_id': 'new'}))
        assignment = {
            'host': 'host', 'state': 'attention', 'cli': 'muse', 'session_id': 'old',
            'error': 'Remote worker exited or failed to start', 'auto_recoveries': [],
        }
        records = {gid: assignment}
        patches = [
            patch.object(maintain_fleet, 'ROOT', root),
            patch.object(maintain_fleet, 'CONTROL', control),
            patch.object(maintain_fleet, 'newest_checkpoint', return_value='cp'),
            patch.object(maintain_fleet, 'inventory', return_value=(None, {})),
            patch.object(maintain_fleet, 'remote_handoff', return_value=True),
            patch.object(maintain_fleet.time, 'monotonic', side_effect=[0, 0, 100]),
            patch.object(maintain_fleet.time, 'sleep', return_value=None),
        ]
        for item in patches:
            item.start()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(lambda: [item.stop() for item in reversed(patches)])
        child = Child(code)
        calls = []

        def start(*args, **kwargs):
            calls.append(json.loads((control / 'assignments.json').read_text()))
            return child

        popen = Mock(side_effect=start)
        patcher = patch.object(maintain_fleet.subprocess, 'Popen', popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return gid, assignment, records, base, calls, popen

    def test_live_broker_is_not_failed_or_quarantined_after_the_wait(self):
        gid, assignment, records, base, calls, _ = self.fixture(None)
        maintain_fleet.auto_recover(gid, assignment, records)
        self.assertEqual(json.loads((base / 'latest.json').read_text())['session_id'], 'new')
        self.assertNotIn('bad_checkpoints', assignment)
        self.assertIn('recovery_in_progress', assignment)
        self.assertIn('still running', assignment['error'])
        self.assertTrue(calls and calls[0][gid]['auto_recoveries'])

    def test_failure_is_decided_after_the_broker_exits(self):
        gid, assignment, records, base, _, _ = self.fixture(1)
        maintain_fleet.auto_recover(gid, assignment, records)
        self.assertEqual(json.loads((base / 'latest.json').read_text())['session_id'], 'old')
        self.assertEqual(assignment['bad_checkpoints'], ['cp'])
        self.assertNotIn('recovery_in_progress', assignment)

    def test_failed_remote_handoff_does_not_mark_the_game_ready(self):
        gid, assignment, records, base, _, popen = self.fixture(None)
        (base / 'manifest.json').write_text(json.dumps({'game_id': gid, 'session_id': 'new'}))
        with patch.object(maintain_fleet, 'inventory', return_value=(None, {gid: [123]})), \
                patch.object(maintain_fleet, 'remote_handoff', return_value=False):
            maintain_fleet.auto_recover(gid, assignment, records)
        self.assertEqual(assignment['state'], 'attention')
        self.assertIn('handoff failed', assignment['error'])
        popen.assert_not_called()

    def test_ssh_errors_are_handoff_failures(self):
        with patch.object(maintain_fleet.subprocess, 'run', return_value=SimpleNamespace(returncode=1)):
            self.assertFalse(maintain_fleet.remote_handoff('game', 'host'))
        with patch.object(maintain_fleet.subprocess, 'run', side_effect=maintain_fleet.subprocess.TimeoutExpired('ssh', 1)):
            self.assertFalse(maintain_fleet.remote_handoff('game', 'host'))


class SaveRestoreTest(unittest.TestCase):
    def game(self, responses):
        calls = []

        def send(command, meta, action):
            calls.append(command)
            return responses[len(calls) - 1]

        return SimpleNamespace(send=send, unresolved_input=None, branch=0, session='session'), calls

    def test_an_error_is_not_a_keypause_and_is_not_retried(self):
        game, calls = self.game([
            {'engine_state': 'error', 'response': "You can't save now"},
        ])
        result = Game.handle(game, {'action': 'restore', 'name': 'slot'})
        self.assertEqual(calls, ['restore'])
        self.assertEqual(len(result['events']), 1)

    def test_an_idle_keypause_retries_once(self):
        game, calls = self.game([
            {'engine_state': 'awaiting_input_or_idle', 'response': '[Press a key.]'},
            {'engine_state': 'awaiting_input_or_idle', 'response': 'Ok.'},
            {'engine_state': 'awaiting_input_or_idle', 'response': 'Restore from which file?'},
            {'engine_state': 'awaiting_input_or_idle', 'response': 'Ok.'},
        ])
        Game.handle(game, {'action': 'restore', 'name': 'slot'})
        self.assertEqual(calls, ['restore', '', 'restore', 'slot.sav'])


if __name__ == '__main__':
    unittest.main()
