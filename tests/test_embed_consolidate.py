"""Tests for undo/context edge cases, embeddings, consolidation, procedures and the memory page API.
A fake embedder stands in for fastembed, so nothing is downloaded. The embedding tests need numpy."""
import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claudebrain import cache, config, lessons, project, recall, store  # noqa: E402
import test_core  # noqa: E402

Base = test_core.Base  # imported names would be collected (and run) twice


class TestFixes(Base):
    _run = test_core.TestCheckpoints._run

    def test_dry_run_sees_earlier_steps(self):
        from claudebrain import checkpoints as cp
        f = self.proj / "a.py"
        f.write_text("v1")
        self._run("c1", "edit", {"filePath": str(f)}, lambda: f.write_text("v2"))
        self._run("c2", "edit", {"filePath": str(f)}, lambda: f.write_text("v3"))
        out = "\n".join(cp.undo("s", all_steps=True, dry_run=True))
        self.assertNotIn("changed again", out)
        self.assertEqual(out.count("would restore"), 2)
        self.assertEqual(f.read_text(), "v3")

    def test_mkdir_is_undone(self):
        from claudebrain import checkpoints as cp
        d = self.proj / "made"
        self._run("c1", "bash", {"command": "mkdir -p made"}, lambda: d.mkdir())
        cp.undo("s")
        self.assertFalse(d.exists())
        d2 = self.proj / "full"
        self._run("c2", "bash", {"command": "mkdir full"}, lambda: d2.mkdir())
        (d2 / "work.txt").write_text("x")  # files added later: never deleted without --force
        self.assertIn("skipped", "\n".join(cp.undo("s")))
        self.assertTrue((d2 / "work.txt").exists())

    def test_context_without_cwd_is_an_error_not_daemon_dir(self):
        from claudebrain import server
        b = server.Brain()
        self.addCleanup(b.db.close)
        b.current = {"profile": "default", "project": "", "cwd": ""}
        with self.assertRaises(ValueError):
            b.context({"session": "s", "query": "x"})


class FakeEmbed:
    """Bag of words over a tiny vocabulary: 'car' and 'automobile' mean the same."""
    VOCAB = [("car", "automobile", "vehicle"), ("deploy", "release", "ship"), ("test", "tests", "pytest"), ("cat",)]

    def embed(self, texts):
        import numpy as np
        for t in texts:
            w = [x.strip(".,;") for x in t.lower().split()]
            yield np.array([sum(x in g for x in w) for g in self.VOCAB] + [0.01], dtype=np.float32)


@unittest.skipUnless(importlib.util.find_spec("numpy"), "numpy not installed")
class TestEmbedConsolidate(Base):
    def setUp(self):
        super().setUp()
        from claudebrain import embed
        config.DEFAULTS["embed"]["enabled"] = True
        embed._models[embed.DEFAULT_MODEL] = FakeEmbed()
        self.key = project.resolve(self.proj)["key"]

    def tearDown(self):
        from claudebrain import embed
        embed._models.clear()
        config.DEFAULTS["embed"]["enabled"] = False
        super().tearDown()

    def _db(self):
        from claudebrain import embed
        db, cfg = cache.connect(), config.load()
        self.addCleanup(db.close)
        cache.refresh(db)
        return db, cfg, embed.update(db, embed.get(cfg))

    def test_hybrid_recall_finds_synonym(self):
        from claudebrain import embed
        store.write("Use the automobile fleet API for vehicle data.", "fact", "shared/local", "p", self.key)
        store.write("The cat sleeps.", "fact", "shared/local", "p", self.key)
        db, cfg, n = self._db()
        self.assertEqual(n, 2)
        self.assertEqual(embed.update(db, embed.get(cfg)), 0)  # nothing new
        got = recall.memories(db, cfg, "p", self.key, "car", 5000)
        self.assertEqual(len(got), 1)  # no keyword match: found by meaning only
        self.assertIn("automobile", got[0][1])

    def test_procedure_items_parse(self):
        r = lessons.parse_review('{"handoff": "h", "brief": null, "lessons": ['
                                 '{"type": "procedure", "text": "1. a 2. b", "scope": "shared/local"}, {"text": "x"}]}')
        self.assertEqual([x["type"] for x in r["lessons"]], ["procedure", "lesson"])

    def test_consolidation_merge_then_approve_retires_originals(self):
        from claudebrain import consolidate
        a = store.write("Run tests with pytest -x in the repo.", "fact", "shared/local", "p", self.key)
        b = store.write("Run tests with pytest -x.", "fact", "shared/local", "p", self.key)
        store.write("The cat sleeps.", "fact", "shared/local", "p", self.key)
        db, cfg, _ = self._db()
        pairs = consolidate.pairs(db, cfg)
        self.assertEqual(len(pairs), 1)
        real = lessons.chat
        lessons.chat = lambda *a, **k: 'ok {"text": "Run tests with pytest -x in the repo. First run `make clean-all`."}'
        try:
            m = consolidate.merge(cfg, *pairs[0][1:])
        finally:
            lessons.chat = real
        self.assertEqual(m["status"], "pending")
        self.assertNotIn("clean-all", m["body"])  # grounded: no invented commands
        cache.refresh(db)
        self.assertEqual(consolidate.pairs(db, cfg), [])  # never proposed twice
        store.revise(m, "p", self.key, status="approved")
        self.assertTrue(store.is_dead(a["path"]) and store.is_dead(b["path"]))

    def test_gui_api(self):
        from claudebrain import server
        store.write("pending note", "lesson", "shared/local", "p", self.key, status="pending")
        b = server.Brain()
        self.addCleanup(b.db.close)
        got = b.memories({"status": "pending"})["memories"]
        self.assertEqual(len(got), 1)
        b.review({"id": got[0]["id"], "action": "approve"})
        self.assertEqual(b.memories({"status": "pending"})["memories"], [])
        self.assertEqual(b.memories({"query": "note"})["memories"][0]["status"], "approved")
        with self.assertRaises(ValueError):
            b.review({"id": "x%", "action": "approve"})


if __name__ == "__main__":
    unittest.main()
