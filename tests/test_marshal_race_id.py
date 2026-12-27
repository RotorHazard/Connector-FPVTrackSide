"""Verify race ownership across RotorHazard save and discard events."""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock

from test_lean_mode import RaceStatus, plugin


class RaceIdTests(unittest.TestCase):
    def setUp(self):
        self.api = MagicMock()
        self.api.race.status = RaceStatus.READY
        self.api.race.clear.side_effect = lambda: self.emit(plugin.Evt.LAPS_CLEAR)
        self.connector = plugin.TracksideConnector(self.api)
        self.pending = []
        self.tags = {}
        db = self.api.db
        db.race_alter.side_effect = self.tag
        db.race_ids_by_attribute.side_effect = lambda name, value: [
            i for i, tag in self.tags.items() if tag == value]
        db.pilot_ids_by_attribute.return_value = [5]
        db.pilotruns_by_race.side_effect = lambda i: [SimpleNamespace(id=i * 10, pilot_id=5)]

    def tag(self, race_id, attributes):
        self.tags[race_id] = attributes['trackside_race_ID']

    def emit(self, event, **args):
        # RHAPI defaults to priority 200. EventManager defers handlers at 100 or above.
        for call in self.api.events.on.call_args_list:
            registered, handler = call.args
            if registered == event:
                if call.kwargs.get('priority', 200) < 100:
                    handler(args)
                else:
                    self.pending.append((handler, args))

    def flush(self):
        while self.pending:
            handler, args = self.pending.pop(0)
            handler(args)

    def save(self, race_id):
        self.emit(plugin.Evt.LAPS_SAVE, race_id=race_id)
        self.emit(plugin.Evt.LAPS_CLEAR)
        self.api.race.status = RaceStatus.READY

    def correct(self, race_id):
        self.connector.race_marshal_update({
            'race_id': race_id, 'pilot_id': 'pilot-5',
            'laps': [{'lap_time_stamp': 1000, 'lap_time': 1000}],
        })

    def test_local_save_after_trackside_save_keeps_original_marshal_target(self):
        self.connector.race_stage({'race_id': 'A'})
        self.save(101)
        self.flush()
        self.save(102)  # Local race, no ts_race_stage.
        self.flush()
        self.correct('A')
        self.assertEqual(self.api.db.pilotrun_alter.call_args.args, (1010,))
        self.assertEqual(self.tags, {101: 'A'})

    def test_local_save_after_abort_is_not_a_marshal_target(self):
        self.connector.race_stage({'race_id': 'A'})
        self.api.race.status = RaceStatus.STAGING
        self.connector.race_abort()
        self.api.race.status = RaceStatus.READY
        self.flush()
        self.save(102)
        self.flush()
        with self.assertLogs(plugin.logger, level='WARNING'):
            self.correct('A')
        self.api.db.pilotrun_alter.assert_not_called()
        self.assertEqual(self.tags, {})

    def test_deferred_handlers_cannot_relabel_previous_save(self):
        self.connector.race_stage({'race_id': 'A'})
        self.save(101)
        # Let the next race stage before any queued callbacks get CPU time.
        self.connector.race_stage({'race_id': 'B'})
        self.flush()
        self.save(102)
        self.flush()
        self.assertEqual(self.tags, {101: 'A', 102: 'B'})
        self.correct('A')
        self.correct('B')
        self.assertEqual([c.args for c in self.api.db.pilotrun_alter.call_args_list],
                         [(1010,), (1020,)])

    def test_live_corrections_stop_after_local_discard(self):
        self.api.race.laps = {'node_index': [
            {'pilot': {'id': 5, 'callsign': 'Ace'}, 'laps': []}]}
        self.connector.race_stage({'race_id': 'A'})
        self.emit(plugin.Evt.RACE_LAPS_REPLACE, seat=0)
        self.flush()
        broadcast = self.api.ui.socket_broadcast
        self.assertEqual(broadcast.call_args.args[1]['race_id'], 'A')
        self.api.race.clear()
        self.flush()
        self.emit(plugin.Evt.RACE_LAPS_REPLACE, seat=0)
        self.flush()
        broadcast.assert_called_once()

    def test_live_correction_cannot_follow_next_stage(self):
        self.api.race.laps = {'node_index': [
            {'pilot': {'id': 5, 'callsign': 'Ace'}, 'laps': []}]}
        self.connector.race_stage({'race_id': 'A'})
        self.emit(plugin.Evt.RACE_LAPS_REPLACE, seat=0)
        self.save(101)
        self.connector.race_stage({'race_id': 'B'})
        self.flush()
        self.assertEqual(self.api.ui.socket_broadcast.call_args.args[1]['race_id'], 'A')
