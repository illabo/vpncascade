import tempfile
import unittest
from pathlib import Path

from orchestrator.router_log import collect, writer


class LogTest(unittest.TestCase):
    def test_filters_events_and_deduplicates_crashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            lines = ["SAVED " + "a"*64, "kernel: Oops", "STREAM",
                     "kernel: sta0: associated", "kernel: SYN_FLOOD DST=1.2.3.4",
                     "fleet-watch: selector switched", "dnsmasq: private.example",
                     "kernel: sta0: password=private", "invalid line"]
            collect(lines[:2], path)
            self.assertFalse((path / "last-crash").exists())
            collect(lines, path)
            collect(lines, path)
            self.assertEqual((path / "crashes.log").read_text().count("Oops"), 1)
            events = (path / "events.log").read_text()
            self.assertIn("associated", events)
            self.assertIn("SYN_FLOOD", events)
            self.assertIn("selector switched", events)
            self.assertNotIn("private", events)
            self.assertNotIn("1.2.3.4", events)

    def test_rotation_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = writer(root / "test.log", 120, 2)
            for n in range(100):
                log.info("mock event %d", n)
            log.handlers[0].close()
            self.assertEqual(len(list(root.iterdir())), 3)
            self.assertLessEqual(sum(f.stat().st_size for f in root.iterdir()), 360)
