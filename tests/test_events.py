"""Numbers of pushed events (/api/events/stream). Run: python -m unittest discover tests"""
import os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rpicore.core.eventbus import EventBus  # noqa: E402
from rpicore.modules.webui import module as W  # noqa: E402


class EventIdTest(unittest.TestCase):
    def run_server(self, at: float, events: int):
        """A server started at this time that has sent this many events."""
        with mock.patch.object(W.time, "time", return_value=at):
            bus = EventBus()
            ui = W.WebuiModule({}, bus)
            bus.tap(ui._on_event)
            for i in range(events):
                bus.emit("camera.motion", {"n": i})
        return ui

    def test_ids_never_repeat_after_a_restart(self):
        old = self.run_server(1_800_000_000, 300)
        new = self.run_server(1_800_000_005, 3)
        seen = {i for i, *_ in old._ev_ring}
        ids = [i for i, *_ in new._ev_ring]
        self.assertEqual(ids, sorted(ids))
        self.assertGreater(ids[0], max(seen))

    def test_client_catches_up_over_a_restart(self):
        last = self.run_server(1_800_000_000, 5)._ev_ring[-1][0]
        new = self.run_server(1_800_000_005, 3)
        self.assertEqual(len(new._events_since(last)), 3)
        self.assertEqual(new._events_since(new._ev_ring[-1][0]), [])
        self.assertEqual(new._events_since(None), [])
        self.assertEqual(len(new._events_since(1307)), 3)          # a number from before this change


if __name__ == "__main__":
    unittest.main()
