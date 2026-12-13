"""Offline tests for claudebrain logic (no model calls). Run: python -m unittest discover tests"""
import shutil
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claudebrain import archive, cache, config, episodes, history, lessons, project, recall, store, sync  # noqa: E402
from claudebrain.util import ulid, ulid_ms  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        os.environ["CLAUDEBRAIN_HOME"] = str(self.home)
        config.DEFAULTS["embed"]["enabled"] = False  # never download a model in tests
        config.DEFAULTS["lessons"]["claude_cli"] = False  # never call the real claude CLI in tests
        config.DEFAULTS["sync"]["drive_marker"] = ".claudebrain-root-test"  # never sync with a real pendrive
        self.proj = self.root / "work" / "P1"
        self.proj.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _as(self, home):
        """Switch to another machine's ~/.claudebrain."""
        os.environ["CLAUDEBRAIN_HOME"] = str(home)


class TestIds(Base):
    def test_ulid_sortable_and_time(self):
        a, b = ulid(), ulid()
        self.assertEqual(len(a), 26)
        self.assertLessEqual(ulid_ms(a), ulid_ms(b))

    def test_sanitize(self):
        self.assertEqual(project.sanitize("My Project!"), "my-project")
        self.assertEqual(project.sanitize("CON"), "_con")
        self.assertEqual(project.sanitize("..."), "project")
        self.assertLessEqual(len(project.sanitize("x" * 100)), 40)

    def test_project_key_stable_and_moves(self):
        a = project.resolve(self.proj)
        self.assertTrue(a["key"].startswith("p1-"))
        self.assertEqual(project.resolve(self.proj / ".")["key"], a["key"])
        moved = self.root / "elsewhere" / "P1"
        moved.parent.mkdir()
        self.proj.rename(moved)
        b = project.resolve(moved)
        self.assertEqual(b["key"], a["key"])
        self.assertIsNone(b["copy_of"])

    def test_copy_detected_and_fork(self):
        a = project.resolve(self.proj)
        copy = self.root / "work" / "P1copy"
        copy.mkdir()
        (copy / project.ID_FILE).write_text((self.proj / project.ID_FILE).read_text())
        self.assertEqual(project.resolve(copy)["copy_of"], str(self.proj))
        store.write("fact one", "fact", "shared/local", "m", a["key"])
        new = project.fork(copy)
        self.assertNotEqual(new, a["key"])
        self.assertTrue((self.home / "shared" / "local" / new).exists())


class TestStoreRecall(Base):
    def test_write_read_revise(self):
        m = store.write("use pytest -x", "lesson", "profile/global", "Model A", "", status="pending", tags=["t"])
        r = store.read(m["path"])
        self.assertEqual((r["body"], r["status"], r["profile"]), ("use pytest -x", "pending", "model-a"))
        n = store.revise(r, "model-a", "", status="approved")
        self.assertTrue(store.is_dead(m["path"]))
        self.assertEqual(n["supersedes"], m["id"])
        with self.assertRaises(ValueError):
            store.write("x", "fact", "shared/local", "m", "")

    def test_recall_layers_budget_and_status(self):
        key = project.resolve(self.proj)["key"]
        store.write("socket timeout fix: raise keepalive", "fact", "shared/local", "m", key)
        store.write("socket pending lesson", "lesson", "shared/local", "m", key, status="pending")
        store.write("other model socket note", "fact", "profile/global", "other", "")
        store.write("user likes zsh", "preference", "shared/global", "m", "")
        db = cache.connect()
        self.addCleanup(db.close)
        cache.refresh(db)
        cfg = config.load()
        text = recall.build(db, cfg, "m", key, "why does the socket timeout?")[0]
        self.assertIn("keepalive", text)
        self.assertIn("zsh", text)
        self.assertNotIn("pending lesson", text)
        self.assertNotIn("other model", text)
        cfg["recall"]["budget_tokens"] = cfg["recall"]["core_tokens"] = 0  # both modes respect their budget
        cfg["recall"]["preferences_tokens"] = 0
        for mode in ("full", "core"):
            cfg["recall"]["mode"] = mode
            self.assertEqual(recall.build(db, cfg, "m", key, "socket")[0], "")


class TestContinuity(Base):
    def _session(self, eps, key, profile="m"):
        eps.turn("s1", profile, key, "fix the flaky login test", 0,
                 [{"role": "user", "text": "fix the flaky login test"},
                  {"role": "assistant", "text": "The race is in auth/session.py; added a lock."}])
        eps.event("s1", "edit", '{"filePath":"auth/session.py"}', True)
        eps.turn("s1", profile, key, "fix the flaky login test", 2,
                 [{"role": "user", "text": "also update the changelog"}])
        return eps.close("s1")

    def test_known_lessons_not_suggested_again(self):
        key = project.resolve(self.proj)["key"]
        store.write("The race is in auth/session.py.", "fact", "shared/local", "m", key, status="approved")
        job = (self._session(episodes.Episodes(), key) or True) and episodes.queue()[0]
        L = lambda t: {"text": t, "scope": "profile/local", "importance": 0.5, "tags": []}
        real, cfg = lessons.chat, config.load()
        cfg["lessons"]["verify"] = False
        lessons.chat = lambda *a, **k: json.dumps({"handoff": "", "brief": "", "lessons": [
            L("the race is in auth/session.py"), L("Add a lock in auth/session.py."), L("Add a lock in auth/session.py")]})
        try:
            r = lessons.review(cfg, job)
        finally:
            lessons.chat = real
        self.assertEqual([x["text"].rstrip(".") for x in r["lessons"]], ["Add a lock in auth/session.py"])

    def test_old_job_does_not_overwrite_newer_handoff(self):
        key = project.resolve(self.proj)["key"]
        eps = episodes.Episodes()
        self._session(eps, key)
        eps.turn("s2", "m", key, "newer", 0, [{"role": "user", "text": "newer"}, {"role": "assistant", "text": "ok"}])
        eps.close("s2")
        old_job, new_job = episodes.queue()
        real = lessons.chat
        lessons.chat = lambda *a, **k: '{"handoff": "from OLD session", "brief": "old brief", "lessons": []}'
        try:
            lessons.review(config.load(), old_job)
        finally:
            lessons.chat = real
        self.assertNotIn("OLD", store.latest("handoff", "m", key)["body"])
        self.assertIsNone(store.latest("brief", "m", key))
        # a session with no reply and no tool use leaves no handoff
        eps.turn("s3", "m", key, "aborted", 0, [{"role": "user", "text": "aborted"}])
        before = store.latest("handoff", "m", key)["id"]
        self.assertIsNone(eps.close("s3"))
        self.assertEqual(store.latest("handoff", "m", key)["id"], before)

    def test_close_writes_history_handoff_and_queue(self):
        key = project.resolve(self.proj)["key"]
        eps = episodes.Episodes()
        self._session(eps, key)
        h = store.latest("handoff", "m", key)
        self.assertIn("fix the flaky login test", h["body"])
        self.assertIn("auth/session.py", h["body"])
        arch = list(history.iter_files())
        self.assertEqual(len(arch), 1)
        self.assertEqual(len(history.load(arch[0])["transcript"]), 3)
        self.assertEqual(episodes.queue()[0]["history"], str(arch[0]))

    def test_recall_shows_brief_handoff_per_model_and_history_search(self):
        key = project.resolve(self.proj)["key"]
        self._session(episodes.Episodes(), key)
        store.write("Flask app; run tests with make test.", "brief", "profile/local", "m", key)
        db = cache.connect()
        self.addCleanup(db.close)
        cache.refresh(db)
        cfg = config.load()
        text = recall.build(db, cfg, "m", key, "hello")[0]
        self.assertIn("## Project brief", text)
        self.assertIn("## Last session", text)
        self.assertIn("search_history", text)
        self.assertEqual(recall.build(db, cfg, "other-model", key, "hello")[0], "")  # per model
        self.assertIn("race", history.search(db, "m", key, "race condition"))
        self.assertIn("changelog", history.read_session("m", key, history.search(db, "m", key, "changelog")
                                                         .split("session ")[1].split(" ")[0]))

    def test_parse_review(self):
        r = lessons.parse_review('<think>{}</think>{"handoff": " did X ", "brief": null, '
                                 '"lessons": [{"text": "L", "scope": "shared/local"}]}')
        self.assertEqual((r["handoff"], r["brief"], len(r["lessons"])), ("did X", None, 1))
        self.assertEqual(lessons.parse_review("garbage"), {"handoff": "", "brief": None, "lessons": []})


class TestActivity(Base):
    def test_indicator_and_run_now(self):
        from claudebrain import server
        config.DEFAULTS["daemon"]["notify"] = False
        b = server.Brain()
        self.addCleanup(b.db.close)
        self.assertFalse(b.activity()["busy"])
        b._begin("model", "summarizing", model=True)
        a = b.activity()
        self.assertTrue(a["busy"] and a["model_busy"])
        self.assertTrue(json.loads((self.home / "run" / "activity.json").read_text())["model_busy"])
        b._end("model")
        self.assertFalse(b.activity()["busy"])
        episodes.queue_add({"episode": None, "history": None})
        self.assertEqual(b.activity()["queue"], 1)  # queued work still needs the model
        self.assertIn("error", b.process({"wait": True}))  # no `claude` CLI: says so instead of hanging
        res = b.flush({"wait": True})
        self.assertEqual(res["sync"]["status"], "no-drive")
        config.DEFAULTS["daemon"]["notify"] = True


class TestLessons(unittest.TestCase):
    def test_parse_validates(self):
        out = lessons.parse('<think>[no]</think> sure: [{"text": "a", "scope": "bad", "importance": 7}, {"x": 1}, '
                            '{"text": "b", "scope": "shared/global", "tags": ["t"]}]')
        self.assertEqual([o["text"] for o in out], ["a", "b"])
        self.assertEqual(out[0]["scope"], "profile/local")
        self.assertEqual(out[0]["importance"], 1.0)
        self.assertEqual(lessons.parse("not json"), [])


class TestSync(Base):
    def _drive(self):
        drive = self.root / "drive"
        drive.mkdir()
        cfg = config.load()
        cfg["sync"]["drive_dirs"] = [str(drive)]
        sync.init_drive(cfg, drive)
        return cfg, drive

    def test_two_machines_converge(self):
        cfg, drive = self._drive()
        a = store.write("from linux", "fact", "shared/global", "m", "")
        self.assertEqual(sync.sync(cfg)["pushed"], 1)
        self._as(self.root / "win")
        self.assertEqual(sync.sync(cfg)["pulled"], 1)
        store.write("from windows", "fact", "shared/global", "m", "")
        store.tombstone(self.root / "win" / a["path"].relative_to(self.home))
        sync.sync(cfg)
        self._as(self.home)
        sync.sync(cfg)
        self.assertTrue(store.is_dead(a["path"]))
        self.assertEqual(len(list(store.iter_files())), 2)
        self.assertEqual(sync.sync(cfg)["pushed"] + sync.sync(cfg)["pulled"], 0)

    def test_corrupt_manifest_returns_status(self):
        cfg, drive = self._drive()
        store.write("a fact", "fact", "shared/global", "m", "")
        sync.sync(cfg)
        (drive / sync.SYNC_DIR / "manifest.json").write_text('{"files": {')  # half-written
        self.assertEqual(sync.sync(cfg)["status"], "drive-corrupt")

    def test_both_sides_edited_keeps_both(self):
        cfg, drive = self._drive()
        m = store.write("shared fact", "fact", "shared/global", "m", "")
        rel = m["path"].relative_to(self.home)
        sync.sync(cfg)
        self._as(self.root / "win")
        sync.sync(cfg)
        w = self.root / "win" / rel
        w.write_text(w.read_text() + "\nedited on windows\n")
        self._as(self.home)
        m["path"].write_text(m["path"].read_text() + "\nedited on linux\n")
        sync.sync(cfg)
        self._as(self.root / "win")
        res = sync.sync(cfg)
        self.assertEqual((res["conflicts"], res["failed"]), ([rel.as_posix()], []))
        conflict = list(w.parent.glob(w.name + ".conflict-*"))
        self.assertIn("edited on linux", conflict[0].read_text())  # the other side's edit is kept
        self.assertIn("edited on windows", w.read_text())
        self._as(self.home)
        sync.sync(cfg)
        self.assertIn("edited on linux", m["path"].read_text() + "".join(
            c.read_text() for c in m["path"].parent.glob(m["path"].name + ".conflict-*")))

    def test_corrupt_drive_file_quarantined(self):
        cfg, drive = self._drive()
        m = store.write("good", "fact", "shared/global", "m", "")
        sync.sync(cfg)
        rel = m["path"].relative_to(self.home).as_posix()
        (drive / sync.SYNC_DIR / rel).write_text("garbage")
        res = sync.sync(cfg)
        self.assertEqual(res["quarantined"], [rel])
        self.assertEqual((drive / sync.SYNC_DIR / rel).read_text(), m["path"].read_text())

    def test_copied_drive_never_rolls_back(self):
        """PD-1 copied to PD-2 by another device; Linux uses PD-1, Windows PD-2, then they swap."""
        cfg, pd1 = self._drive()
        m = store.write("plan v1", "fact", "shared/global", "m", "")
        rel = m["path"].relative_to(self.home)
        sync.sync(cfg)
        pd2 = self.root / "pd2"
        shutil.copytree(pd1, pd2)                              # the copy made elsewhere
        m["path"].write_text(m["path"].read_text() + "\nlinux v2\n")
        sync.sync(cfg)                                          # linux: PD-1 gets v2
        self._as(self.root / "win")
        cfg["sync"]["drive_dirs"] = [str(pd2)]
        self.assertEqual(sync.sync(cfg)["pulled"], 1)           # windows starts from PD-2 (v1)
        store.write("from windows", "fact", "shared/global", "m", "")
        sync.sync(cfg)
        self._as(self.home)                                     # linux now uses PD-2: older v1 + windows' memory
        r = sync.sync(cfg)
        self.assertTrue(r["diverged"])
        self.assertIn("linux v2", m["path"].read_text())        # never rolled back to v1
        self.assertEqual(len([f for f in store.iter_files() if "from windows" in f.read_text()]), 1)
        self.assertFalse(sync.sync(cfg)["diverged"])            # back to normal after one sync

    def test_no_drive(self):
        self.assertEqual(sync.sync(config.load())["status"], "no-drive")


class TestArchive(Base):
    def test_round_trip_and_zip_slip(self):
        store.write("keep me", "fact", "shared/global", "m", "")
        z = archive.export(self.root)
        self._as(self.root / "other")
        res = archive.import_(z)
        self.assertEqual(len(res["new"]), 1)
        self.assertEqual(archive.import_(z)["same"], 1)
        bad = self.root / "bad.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("../evil.md", b"x")
            zf.writestr("manifest.json", json.dumps({"format": 1, "files": {"../evil.md": "0"}}))
        self.assertEqual(archive.import_(bad)["bad"], ["../evil.md"])
        self.assertFalse((self.root / "evil.md").exists())


if __name__ == "__main__":
    unittest.main()


class TestHarnessV3(Base):
    def _brain(self):
        from claudebrain import server
        b = server.Brain()
        self.addCleanup(b.db.close)
        return b

    def test_block_is_frozen_and_delta_adds_new(self):
        b = self._brain()
        key = project.resolve(self.proj)["key"]
        store.write("socket timeout is 30s in net/client.py", "fact", "shared/local", "m", key)
        store.write("deploy uses rsync to the lab box", "fact", "shared/local", "m", key)
        ctx = {"cwd": str(self.proj), "session": "s1", "model": "m"}
        first = b.context(ctx | {"query": "socket timeout", "recall": True})["text"]
        again = b.context(ctx | {"query": "how do we deploy", "recall": True})["text"]
        self.assertEqual(first, again)  # same bytes every call: prompt cache stays valid
        self.assertIn("socket", first)
        d = b.context(ctx | {"query": "how do we deploy with rsync", "recall": "delta"})["text"]
        self.assertIn("rsync", d)
        self.assertNotIn("socket", d)  # already in the block

    def test_fix_memory_and_hint(self):
        b = self._brain()
        key = project.resolve(self.proj)["key"]
        ctx = {"cwd": str(self.proj), "session": "s1", "model": "m", "query": "build"}
        b.context(ctx | {"recall": True})
        ev = lambda cmd, ok, err="": b.event({"session": "s1", "tool": "bash", "ok": ok, "error": err,
                                               "args": json.dumps({"command": cmd})})
        self.assertEqual(ev("pip install foo", False, "exit 1: externally-managed-environment")["hint"], "")
        ev("pip install --user --break-system-packages foo", True)
        b.context(ctx | {"session": "s2", "recall": True})
        r = b.event({"session": "s2", "tool": "bash", "ok": False, "error": "exit 1: externally-managed-environment",
                     "args": json.dumps({"command": "pip install bar"})})
        self.assertIn("break-system-packages", r["hint"])
        # unrelated program: no false fix
        r = b.event({"session": "s2", "tool": "bash", "ok": False, "error": "exit 1: externally-managed-environment",
                     "args": json.dumps({"command": "npm install bar"})})
        self.assertEqual(r["hint"], "")

    def test_file_notes_once_per_session(self):
        b = self._brain()
        key = project.resolve(self.proj)["key"]
        store.write("calc.py divides by zero when the list is empty", "lesson", "shared/local", "m", key)
        ctx = {"cwd": str(self.proj), "session": "s1", "model": "m", "query": "hello"}
        b.context(ctx | {"recall": True})
        r = b.event({"session": "s1", "tool": "read", "ok": True, "args": json.dumps({"filePath": "/x/calc.py"})})
        self.assertIn("divides by zero", r["hint"])
        r = b.event({"session": "s1", "tool": "read", "ok": True, "args": json.dumps({"filePath": "/x/calc.py"})})
        self.assertEqual(r["hint"], "")

    def test_tasks_and_plan_in_block(self):
        from claudebrain import server
        b = self._brain()
        key = project.resolve(self.proj)["key"]
        b.current = {"profile": "m", "project": key, "cwd": str(self.proj)}
        out = b._tool("task_add", {"text": "write tests for parser"})
        tid = out.split()[-1].rstrip(".")
        b._save_plan("1. read parser.py\n2. add tests\n3. run them and fix what breaks, then update the docs and the changelog", "default", key)
        ctx = {"cwd": str(self.proj), "session": "s1", "model": "m", "query": "x"}
        text = b.context(ctx | {"recall": True})["text"]
        self.assertIn("write tests for parser", text)
        self.assertIn("## Latest plan", text)
        server.done_task(key, tid, "m")
        self.assertEqual(store.open_tasks(key), [])

    def test_fade_only_after_a_month(self):
        st = {}
        young = ulid()
        st[young] = {"shown": 9}
        self.assertFalse(recall.faded(st, young, ulid_ms(young) + 29 * recall.DAY, 30))
        self.assertTrue(recall.faded(st, young, ulid_ms(young) + 31 * recall.DAY, 30))
        st[young]["used"] = 1
        self.assertFalse(recall.faded(st, young, ulid_ms(young) + 400 * recall.DAY, 30))
        self.assertLess(recall.rank({"x": {"wrong": 1}}, "x"), recall.rank({}, "x"))

    def test_ground_drops_unsupported_claims(self):
        rec = "user: fix calc.py\ntool: edit calc.py ok\nassistant: done"
        out = lessons.ground("Fixed calc.py. Run: `python app.py` to start.\nNext: add tests.", rec)
        self.assertIn("calc.py", out)
        self.assertNotIn("app.py", out)
        self.assertIn("add tests", out)

    def test_resumed_session_appends_transcript(self):
        eps = episodes.Episodes()
        eps.turn("s1", "m", "k", "a", None, [{"role": "user", "text": "first"}])
        eps.turn("s1", "m", "k", "b", None, [{"role": "user", "text": "second"}])  # new plugin process
        self.assertEqual([m["text"] for m in eps._load("s1")["transcript"]], ["first", "second"])


class TestCheckpoints(Base):
    def _run(self, call, tool, args, action):
        from claudebrain import checkpoints as cp
        r = cp.before("s", call, tool, args, str(self.proj), "k")
        action()
        cp.after("s", call)
        return r

    def test_edit_then_undo_and_newer_work_is_safe(self):
        from claudebrain import checkpoints as cp
        f = self.proj / "a.py"
        f.write_text("v1")
        self._run("c1", "edit", {"filePath": str(f)}, lambda: f.write_text("v2"))
        self._run("c2", "write", {"filePath": str(self.proj / "new.py")}, lambda: (self.proj / "new.py").write_text("x"))
        cp.undo("s")  # last step: the new file goes away
        self.assertFalse((self.proj / "new.py").exists())
        f.write_text("v3 by the user")  # changed after the model's step
        out = "\n".join(cp.undo("s"))
        self.assertIn("changed again", out)
        self.assertEqual(f.read_text(), "v3 by the user")

    def test_bash_rm_mv_redirect(self):
        from claudebrain import checkpoints as cp
        d = self.proj / "src"
        (d / "deep").mkdir(parents=True)
        (d / "deep" / "x.txt").write_text("keep me")
        (self.proj / "old.txt").write_text("old")
        (self.proj / "log.txt").write_text("log1")
        import shutil as sh

        def act():
            sh.rmtree(d)
            (self.proj / "old.txt").rename(self.proj / "new.txt")
            (self.proj / "log.txt").write_text("clobbered")
        r = self._run("c1", "bash", {"command": "rm -rf src && mv old.txt new.txt; echo hi > log.txt 2>/dev/null"}, act)
        self.assertEqual(r["warnings"], [])
        cp.undo("s")
        self.assertEqual((d / "deep" / "x.txt").read_text(), "keep me")
        self.assertEqual((self.proj / "old.txt").read_text(), "old")
        self.assertFalse((self.proj / "new.txt").exists())
        self.assertEqual((self.proj / "log.txt").read_text(), "log1")

    def test_blind_spots_are_reported(self):
        from claudebrain import checkpoints as cp
        w = []
        cp.bash_paths('find . -name "*.pyc" -delete', self.proj, w)
        cp.bash_paths("python3 build.py", self.proj, w)
        cp.bash_paths("rm $FILE", self.proj, w)
        self.assertEqual(len(w), 3)
        w = []
        paths = cp.bash_paths("sed -i 's/a/b/' x.py && cp a.py b/ && ls -la", self.proj, w)
        self.assertEqual([p.name for p in paths], ["x.py", "b"])

    def test_mv_into_directory(self):
        from claudebrain import checkpoints as cp
        (self.proj / "dst").mkdir()
        (self.proj / "f.txt").write_text("f")
        self._run("c1", "bash", {"command": "mv f.txt dst"},
                  lambda: (self.proj / "f.txt").rename(self.proj / "dst" / "f.txt"))
        cp.undo("s")
        self.assertTrue((self.proj / "f.txt").exists())
        self.assertFalse((self.proj / "dst" / "f.txt").exists())


class TestEdgeCases(Base):
    def test_model_answer_with_chatter(self):
        r = lessons.parse_review('<think>{x}</think>Here:\n{"handoff": "did a", "lessons": []}\nNote: use {braces}.')
        self.assertEqual(r["handoff"], "did a")
        self.assertEqual(lessons.parse_review('<think>{"handoff": "draft"} cut off')["handoff"], "")
        self.assertEqual(lessons.parse('[{"text": "a"}] and [b]')[0]["text"], "a")

    def test_client_without_daemon_is_oserror(self):
        from claudebrain import server
        old, config.DEFAULTS["daemon"]["port"] = config.DEFAULTS["daemon"]["port"], 1  # nothing listens there
        try:
            with self.assertRaises(OSError):  # `status` prints "not running" on OSError
                server.client("/api/status", timeout=2)
        finally:
            config.DEFAULTS["daemon"]["port"] = old

    def test_git_bash_drive_paths(self):
        from claudebrain.checkpoints import _drive_path
        self.assertEqual(_drive_path("/c/Users/x/a.txt", True), "C:/Users/x/a.txt")
        self.assertEqual(_drive_path("/cc/x", True), "/cc/x")
        self.assertEqual(_drive_path("/c/x", False), "/c/x")  # Linux/macOS: a real folder named c

    def test_setup_claude_merges_and_is_idempotent(self):
        from claudebrain import setup_claude as sc
        cc, desk = self.root / "cc", self.root / "desk"
        desk.mkdir()
        cc.mkdir()
        (cc / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]},
                                                       "theme": "dark"}))
        for _ in range(2):
            sc.commands(cc, "C:/u/.claudebrain/bin/claudebrain.cmd")
            sc.settings(cc, "C:/u/.claudebrain/bin/claudebrain-hook.cmd")
            sc.desktop("C:/py.exe", ["-P", "-m", "claudebrain.mcp_stdio"], {"CLAUDEBRAIN_HOME": "C:/u/.claudebrain"}, desk)
        s = json.loads((cc / "settings.json").read_text())
        self.assertEqual(s["theme"], "dark")
        self.assertEqual(len(s["hooks"]["Stop"]), 2)  # yours kept, ours added once
        self.assertEqual(s["hooks"]["PreToolUse"][0]["matcher"], sc.MATCHER)
        self.assertTrue((cc / "settings.json.bak-claudebrain").exists())
        brain = (cc / "commands" / "brain.md").read_text()
        self.assertIn("allowed-tools: Bash(C:/u/.claudebrain/bin/claudebrain.cmd:*)", brain)
        self.assertIn("!`C:/u/.claudebrain/bin/claudebrain.cmd $ARGUMENTS`", brain)
        d = json.loads((desk / "claude_desktop_config.json").read_text())["mcpServers"]["claudebrain"]
        self.assertEqual(d["env"], {"CLAUDEBRAIN_HOME": "C:/u/.claudebrain"})

    def test_cli_bad_input_is_a_message(self):
        from claudebrain import cli
        os.chdir(self.proj)
        for argv in (["approve", "%"], ["tasks", "add"], ["tasks", "done", "NOPE"]):
            with self.assertRaises(SystemExit) as e:
                cli.main(argv)
            self.assertIsInstance(e.exception.code, str)

    def test_huge_dir_snapshot_stops_early(self):
        from claudebrain import checkpoints
        d = self.root / "big"
        d.mkdir()
        for i in range(checkpoints.MAX_TREE_FILES + 5):
            (d / str(i)).touch()
        warn = []
        self.assertIsNone(checkpoints.snap("s", d, warn))
        self.assertIn("too big", warn[0])
