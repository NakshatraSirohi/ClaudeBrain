"""On/Off, project choice, Desktop chat memory, tray files. Run: python -m unittest discover -s tests"""
import contextlib
import io
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claudebrain import cache, cli, config, recall, server, store, sync, tray  # noqa: E402
from tests.test_core import Base  # noqa: E402


class TestSwitch(Base):
    def test_main_switch_parts_and_duration(self):
        cfg = config.load()
        self.assertTrue(all(config.active(cfg, p, "k") for p in config.PARTS))
        config.set_switch(True)
        cfg = config.load()
        self.assertEqual([p for p in config.PARTS if config.active(cfg, p, "k")], ["undo"])  # keep_undo default
        config.set_value("switch", "keep_jit", True)
        self.assertTrue(config.active(config.load(), "jit", "k"))
        config.set_value("switch", "undo", False)  # the undo switch turns copies off even while on
        config.set_switch(False)
        self.assertFalse(config.active(config.load(), "undo", "k"))
        st = config.set_switch(True, 30)
        self.assertTrue(st["off"])
        self.assertAlmostEqual(st["until"], time.time() + 1800, delta=5)
        config.set_value("switch", "until", int(time.time()) - 1)  # a timed off ends on its own
        self.assertFalse(config.switch_state()["off"])

    def test_projects_only_and_except(self):
        config.set_project("a", False)  # mode all -> except, with a switched off
        cfg = config.load()
        self.assertEqual((cfg["switch"]["mode"], cfg["switch"]["projects"]), ("except", ["a"]))
        self.assertFalse(config.active(cfg, "start", "a"))
        self.assertTrue(config.active(cfg, "start", "b"))
        self.assertTrue(config.active(cfg, "undo", "a"))  # undo runs outside the chosen projects
        config.save_settings([{"section": "switch", "key": "mode", "value": "only"},
                              {"section": "switch", "key": "projects", "value": []}])
        config.set_project("b", True)
        cfg = config.load()
        self.assertTrue(config.project_on(cfg, "b"))
        self.assertFalse(config.project_on(cfg, "a"))
        self.assertTrue(config.active(cfg, "tools", None))  # not project-bound (Desktop)

    def test_global_origin_tag_and_only_mode_recall(self):
        mine = store.write("deploy needs the vpn token rotated", "fact", "shared/global", "opus", "keep")
        other = store.write("deploy uses the staging vpn", "fact", "shared/global", "opus", "scratch")
        old = store.write("deploy on fridays is banned", "fact", "shared/global", "opus", "", origin="")
        self.assertIn("from:keep", mine["tags"])
        self.assertFalse([t for t in old["tags"] if t.startswith("from:")])
        new = store.revise(mine, "opus", "scratch", importance=0.9)  # revising keeps the first origin only
        self.assertEqual([t for t in new["tags"] if t.startswith("from:")], ["from:keep"])
        config.save_settings([{"section": "switch", "key": "mode", "value": "only"},
                              {"section": "switch", "key": "projects", "value": ["keep"]}])
        db = cache.connect()
        cache.refresh(db)
        ids = {i for i, _ in recall.memories(db, config.load(), "opus", "keep", "deploy vpn", 5000)}
        self.assertIn(new["id"], ids)
        self.assertIn(old["id"], ids)  # no origin: stays visible
        self.assertNotIn(other["id"], ids)
        db.close()

    def test_desktop_memory_is_its_own(self):
        b = server.Brain()
        try:
            out = b._tool("remember", {"text": "I prefer metric units"}, glob=True)
            self.assertIn("Desktop memory", out)
            files = list((config.home() / "desktop").rglob("*.md"))
            self.assertEqual(len(files), 1)
            self.assertNotIn("desktop", [m["scope"] for m in b.memories({})["memories"]])  # not in Memories tab
            store.write("metric units for code too", "fact", "shared/global", "opus", "")
            self.assertNotIn("code too", b._tool("recall", {"query": "metric units"}, glob=True))
            config.set_value("desktop", "reads_code", True)
            self.assertIn("code too", b._tool("recall", {"query": "metric units"}, glob=True))
            mid = b.desktop_api({})["memories"][0]["id"]
            b.desktop_api({"action": "copy", "id": mid})
            pend = b.memories({"status": "pending"})["memories"]
            self.assertEqual([(m["scope"], m["source"]) for m in pend], [("shared/global", f"desktop:{mid}")])
            self.assertTrue(files[0].exists())  # the original stays
            config.set_value("desktop", "enabled", False)
            self.assertIn("turned off", b._tool("recall", {"query": "metric"}, glob=True))
            config.set_switch(True)
            self.assertIn("paused", b._tool("task_list", {}))
            self.assertIn("desktop", sync.ROOTS)
        finally:
            b.db.close()

    def test_code_reads_desktop(self):
        store.write("my cat is called Miso", "fact", store.DESKTOP, "", "")
        db = cache.connect()
        cache.refresh(db)
        cfg = config.load()
        self.assertFalse(recall.memories(db, cfg, "opus", "", "cat Miso", 5000))
        cfg["desktop"]["code_reads"] = True
        self.assertTrue(recall.memories(db, cfg, "opus", "", "cat Miso", 5000))
        db.close()

    def test_cli_off_on(self):
        out = io.StringIO()
        with mock.patch.object(server, "client", side_effect=OSError("no daemon")), contextlib.redirect_stdout(out):
            cli.main(["off", "2h"])
            self.assertTrue(config.switch_state()["off"])
            cli.main(["on"])
        self.assertFalse(config.switch_state()["off"])
        self.assertIn("ClaudeBrain is off until", out.getvalue())
        with self.assertRaises(SystemExit):
            cli._minutes("soon")
        self.assertEqual(cli._minutes("1d"), 1440)

    def test_tray_autostart_files(self):
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": "/x/cfg"}):
            files = {str(k): v for k, v in tray.autostart_files().items()}
        self.assertIn("tray", files["/x/cfg/autostart/claudebrain-tray.desktop"])
        self.assertTrue(any(" ui" in v and "Terminal=false" in v for v in files.values()))


if __name__ == "__main__":
    unittest.main()
