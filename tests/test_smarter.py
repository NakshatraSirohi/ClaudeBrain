"""Tests for the 'fewer, better memories' features: measuring, A/B, core block, adapt, one-liners,
lesson strictness, source files, contradictions, just-in-time rules, structured handoff, promotion, digest."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from test_care import CareBase  # noqa: E402
from claudebrain import cache, care, config, episodes, lessons, recall, store  # noqa: E402


class TestMeasure(CareBase):
    def test_session_log_rate_and_ab(self):                                 # 1 + 2
        for i in range(25):
            self.mem(f"socket timeout fix number {i}: raise keepalive{i}")
        b = self.brain()
        r = b.context({"session": "s1", "cwd": str(self.proj), "recall": True, "query": "socket timeout"})
        self.assertIn("keepalive", r["text"])
        row = recall.load_log()["s1"]
        self.assertEqual(row["arm"], "on")
        self.assertGreater(row["shown"], 0)
        self.assertGreater(row["tokens"], 0)
        b.context({"session": "s1", "cwd": str(self.proj), "recall": "delta", "query": "no, that's wrong"})
        self.assertEqual(recall.load_log()["s1"]["corrections"], 1)
        b.cfg["measure"].update(ab_enabled=True, ab_off=2, ab_of=2)          # every session off
        r = b.context({"session": "s2", "cwd": str(self.proj), "recall": True, "query": "socket timeout"})
        self.assertEqual(r["text"], "")
        self.assertEqual(recall.load_log()["s2"]["arm"], "off")
        self.assertEqual(b.pretool({"session": "s2", "args": {"command": "x"}})["text"], "")
        eff = care.effectiveness(b.db)
        self.assertEqual((eff["arms"]["on"]["sessions"], eff["arms"]["off"]["sessions"]), (1, 1))
        self.assertIsNotNone(recall.use_rate())                                # 20+ shown
        st = b.insights({})["stats"]                                          # Stats tab
        self.assertEqual((st["totals"]["sessions"], st["totals"]["off"]), (2, 1))
        self.assertEqual(st["counts"]["status"]["approved"], 25)
        self.assertEqual(sum(d["sessions"] for d in st["daily"].values()), 2)
        self.assertEqual(st["recent"][0]["arm"], "off")

    def test_core_compact_and_adapt(self):                                     # 3 + 4 + 5
        long = "socket timeout handling: " + "keepalive tuning details " * 40
        m = self.mem(long)
        for i in range(30):
            self.mem(f"socket timeout extra note {i} about retries and backoff in module_{i}")
        cache.refresh(self.db)
        cfg = config.load()
        cfg["adapt"]["enabled"] = False
        cfg["recall"]["mode"] = "full"
        full = recall.build(self.db, cfg, "m", self.key, "socket timeout")[0]
        cfg["recall"]["mode"] = "core"
        cfg["recall"]["core_tokens"] = 600
        core = recall.build(self.db, cfg, "m", self.key, "keepalive tuning details")[0]
        self.assertLess(len(core), len(full))
        self.assertIn("recall tool", core)
        self.assertIn(" …", core)                                              # one line, full text via id
        b = self.brain()
        full_text = b._tool("recall", {"id": m["id"][-6:]})
        self.assertIn(" ".join(long.split()), full_text)
        st = recall.load_stats()                                               # adapt: shown 8x, never used
        st[m["id"]] = {"shown": 8}
        recall.save_stats(st)
        cfg["adapt"]["enabled"] = True
        self.assertNotIn(m["id"][-6:], recall.build(self.db, cfg, "m", self.key, "socket timeout handling")[0])
        self.assertIn(m["id"][-6:], recall.build(self.db, cfg, "m", self.key, "socket timeout handling", auto=False)[0])
        recall.log_session("x", shown=100, used=2)                             # 2% used: block shrinks
        cfg["recall"]["core_tokens"] = 4000
        self.assertLess(recall.budget_for(cfg), 4000)
        self.assertGreaterEqual(recall.budget_for(cfg), cfg["adapt"]["min_tokens"])

    def test_stats_follow_a_new_version(self):
        m = self.mem("x fact")
        recall.bump([m["id"]], "used", 4)
        new = store.revise(m, "m", self.key, importance=0.9)
        self.assertEqual(recall.load_stats()[new["id"]]["used"], 4)


class TestQuality(CareBase):
    def test_strictness_and_custom_prompt(self):                              # 6
        self.assertTrue(lessons.generic("Always double-check your work before committing.", "balanced"))
        self.assertFalse(lessons.generic("Always double-check your work.", "relaxed"))
        self.assertFalse(lessons.generic("Tests run with `make check`, not pytest.", "very strict"))
        self.assertTrue(lessons.generic("Be careful with the database.", "strict"))
        cfg = config.load()
        cfg["lessons"]["strictness"] = "strict"
        self.assertIn(lessons.STRICTNESS["strict"], lessons.review_prompt(cfg))
        cfg["lessons"]["custom_prompt"] = "MY OWN RULES"
        self.assertNotIn("MY OWN RULES", lessons.review_prompt(cfg))          # only for the custom level
        cfg["lessons"]["strictness"] = "custom"
        self.assertIn("MY OWN RULES", lessons.review_prompt(cfg))
        self.assertNotIn(lessons.STRICTNESS["strict"], lessons.review_prompt(cfg))
        cfg["lessons"]["custom_prompt"] = " "                                 # empty custom = balanced
        self.assertIn(lessons.STRICTNESS["balanced"], lessons.review_prompt(cfg))
        self.assertFalse(lessons.generic("Always double-check your work.", "custom"))
        config.save_settings([{"section": "lessons", "key": "strictness", "value": "very strict"},
                              {"section": "lessons", "key": "custom_prompt", "value": "line 1\nline \"2\""}])
        self.assertEqual(config.load()["lessons"]["custom_prompt"], "line 1\nline \"2\"")
        with self.assertRaises(ValueError):
            config.save_settings([{"section": "lessons", "key": "strictness", "value": "lax"}])
        self.assertIn("very strict", config.settings_view()["previews"]["lessons.strictness"])

    def test_sources_tracked(self):                                            # 7
        (self.proj / "src").mkdir()
        f = self.proj / "src" / "db.py"
        f.write_text("def open_pool():\n    pass\n")
        tags = care.source_tags("Call `open_pool` in db.py before queries.", self.key)
        self.assertIn("src:src/db.py", tags)
        self.assertIn("anchor:open_pool", tags)
        self.mem("Call `open_pool` in db.py before queries.", tags=tags)
        cache.refresh(self.db)
        self.assertEqual(care.sweep(self.db, config.load()), {})
        f.write_text("def connect():\n    pass\n")                            # renamed: memory is stale
        cache.refresh(self.db)
        self.assertEqual(care.sweep(self.db, config.load()), {"source_changed": 1})
        self.assertEqual(care.source_check(["src:src/gone.py"], self.key), "source_gone")

    def test_contradictions(self):                                             # 8
        self.mem("Run the tests with `pytest` in this project.", status="approved")
        cache.refresh(self.db)
        self.assertTrue(care.contradictions(self.db, config.load(), "X", "Run the tests with `vitest` in this project."))
        self.assertTrue(care.contradictions(self.db, config.load(), "X", "Do not run the tests with `pytest` in this project."))
        self.assertFalse(care.contradictions(self.db, config.load(), "X", "Deploy happens on Fridays only."))
        b = self.brain()
        out = b._tool("remember", {"text": "Run the tests with `vitest` in this project."})
        self.assertIn("may contradict", out)


class TestTiming(CareBase):
    def test_just_in_time_rules(self):                                         # 9
        self.mem("Never edit anything in ClaudeBrain/git-ready; the user maintains it by hand.")
        self.mem("The file notes.md describes the layout.")                    # not a rule: never fires
        self.mem("Steps: 1. edit README.md. 2. Never push without tests.", type="procedure")  # procedure: never fires
        self.mem("Update README.md often. We never use tabs.")                 # rule word in another sentence
        b = self.brain()
        b.context({"session": "s", "cwd": str(self.proj), "recall": True, "query": "hello"})
        r = b.pretool({"session": "s", "edit": False, "args": {"file_path": "/home/u/ClaudeBrain/git-ready/x.py"}})
        self.assertIn("git-ready", r["text"])
        again = b.pretool({"session": "s", "edit": False, "args": {"file_path": "/home/u/ClaudeBrain/git-ready/y.py"}})
        self.assertEqual(again["text"], "")                                    # once per session
        self.assertEqual(b.pretool({"session": "s", "args": {"file_path": "/x/notes.md"}})["text"], "")
        self.assertEqual(b.pretool({"session": "s", "args": {"command": "grep x README.md"}})["text"], "")
        b.cfg["jit"]["enabled"] = False
        self.assertEqual(b.pretool({"session": "t", "args": {"file_path": "/a/ClaudeBrain/git-ready/z"}})["text"], "")

    def test_structured_handoff(self):                                         # 10
        ev = [{"tool": "Bash", "args": json.dumps({"command": "python -m unittest"}), "ok": False, "error": "1 failed"},
              {"tool": "Bash", "args": json.dumps({"command": "python -m unittest"}), "ok": True, "error": ""},
              {"tool": "Bash", "args": json.dumps({"command": "ls"}), "ok": True, "error": ""}]
        self.assertEqual(episodes._checks(ev), ["`python -m unittest` passed"])
        h = episodes.write_handoff({"started": time.time() - 60, "last": time.time(), "events": ev,
                                    "queries": ["fix the bug"], "profile": "m", "project": self.key})
        self.assertIn("Verified: `python -m unittest` passed", h["body"])
        self.assertIn("Goal: fix the bug", h["body"])


class TestCareLoop(CareBase):
    def test_promotion_and_digest(self):                                       # 11 + 12
        m = self.mem("Use `uv run` for every Python command here.")
        recall.bump([m["id"]], "used", 12)
        self.mem("new idea", status="pending")
        b = self.brain()
        ins = b.insights({})
        self.assertEqual([p["id"] for p in ins["promote"]], [m["id"]])
        self.assertEqual(ins["digest"]["new"], 1)
        self.assertIn("1 ready for CLAUDE.md", care.digest_text(ins["digest"]))
        r = b.review({"id": m["id"], "action": "promote"})
        self.assertIn("uv run", Path(r["claude_md"]).read_text())
        cache.refresh(b.db)
        self.assertEqual(b.insights({})["promote"], [])                       # promoted: not offered again
        self.assertNotIn("uv run", recall.build(b.db, b.cfg, "m", self.key, "python uv run command")[0])  # retired
        b.upkeep()
        self.assertTrue((config.home() / "run" / "digest.json").exists())


if __name__ == "__main__":
    unittest.main()
