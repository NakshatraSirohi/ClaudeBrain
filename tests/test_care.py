"""Review sweep, feedback, expiry, similar memories, overview, CLAUDE.md, backups, doctor, self-restart, UI API."""
import contextlib
import io
import os
import sys
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claudebrain import cache, care, cli, config, project, recall, store, sync  # noqa: E402
import test_core  # noqa: E402

Base = test_core.Base


class CareBase(Base):
    def setUp(self):
        super().setUp()
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "cc")
        self.addCleanup(os.environ.pop, "CLAUDE_CONFIG_DIR", None)
        self.key = project.resolve(self.proj)["key"]
        self.db = cache.connect()
        self.addCleanup(self.db.close)

    def brain(self):
        from claudebrain import server
        b = server.Brain()
        self.addCleanup(b.db.close)
        b.current = {"profile": "m", "project": self.key, "cwd": str(self.proj)}
        return b

    def mem(self, body, **kw):
        return store.write(body, kw.pop("type", "fact"), kw.pop("scope", "shared/local"), "m", self.key, **kw)

    def pending(self):
        cache.refresh(self.db)
        return [store.read(p) for (p,) in self.db.execute("SELECT path FROM mem WHERE status='pending' AND dead=0")]

    def cli(self, *argv):
        out, cwd = io.StringIO(), os.getcwd()
        os.chdir(self.proj)
        try:
            with contextlib.redirect_stdout(out):
                cli.main(["--profile", "m", *argv])
        finally:
            os.chdir(cwd)
        return out.getvalue()


class TestSweep(CareBase):
    def test_expiry_parse(self):
        self.assertEqual(care.expiry(""), "")
        self.assertEqual(care.expiry("2027-01-31"), "2027-01-31")
        self.assertGreater(care.expiry("2w"), care.expiry("1d"))
        with self.assertRaises(ValueError):
            care.expiry("soon")

    def test_expired_wrong_unused_go_to_review_never_deleted(self):
        exp = self.mem("daemon runs as pid 4242", tags=["expires:2000-01-01"])
        wrong = self.mem("tests run with pytest")
        unused = self.mem("the logo is blue")
        keep = self.mem("build with make dev")
        recall.save_stats({wrong["id"]: {"wrong": 3}, unused["id"]: {"shown": 9}})
        cfg = config.load()
        cfg["recall"]["fade_after_days"] = -1  # "unused" needs an old memory: pretend it is
        cache.refresh(self.db)
        self.assertEqual(care.sweep(self.db, cfg), {"expired": 1, "wrong": 1, "unused": 1})
        for m in (exp, wrong, unused):
            self.assertTrue(m["path"].exists(), "the old version stays on disk")
            self.assertTrue(store.is_dead(m["path"]))
        pend = self.pending()
        self.assertEqual(len(pend), 3)
        self.assertNotIn(keep["id"], [m["id"] for m in pend])
        e = next(m for m in pend if "pid" in m["body"])
        self.assertEqual(care.reasons(e["tags"]), ["expired"])
        back = store.revise(e, "m", self.key, **care.approve_changes(e))
        self.assertEqual((back["tags"], back["status"]), ([], "approved"))

    def test_last_use_counts_as_fresh(self):
        self.assertGreater(recall.fresh({"X": {"last_used": time.time()}}, "X", 0), 0)
        self.assertEqual(recall.fresh({}, "X", 5), 5)


class TestFeedback(CareBase):
    def test_outdated_and_three_wrongs(self):
        b = self.brain()
        a = self.mem("branch feature-x is open")
        c = self.mem("the api runs on port 8080")
        self.assertIn("review", b._tool("memory_feedback", {"id": a["id"][-6:], "verdict": "outdated"}))
        for _ in range(2):
            self.assertEqual(b._tool("memory_feedback", {"id": c["id"][-6:], "verdict": "wrong"}), "Noted: wrong.")
        self.assertIn("review", b._tool("memory_feedback", {"id": c["id"][-6:], "verdict": "wrong"}))
        self.assertEqual(sorted(care.reasons(m["tags"])[0] for m in self.pending()), ["outdated", "wrong"])

    def test_remember_tool_expires(self):
        self.brain()._tool("remember", {"text": "server pid is 99", "expires": "3d"})
        self.assertTrue(care.expires_of(self.pending()[0]["tags"]))


class TestSimilarOverviewMd(CareBase):
    def test_similar_pair_shown_in_review(self):
        self.mem("the tests run with pytest in the tests folder")
        p = self.mem("the tests run with unittest in the tests folder", status="pending")
        self.mem("deploy with docker compose")
        cache.refresh(self.db)
        sim = care.similar(self.db, config.load(), p["id"], p["body"])
        self.assertEqual(len(sim), 1)
        self.assertIn("pytest", sim[0][1])
        self.assertIn("similar to approved", self.cli("review", "--list"))

    def test_overview(self):
        store.write("add login page", "task", "shared/local", "m", self.key)
        store.write("Worked on the parser; next: tests", "handoff", "profile/local", "m", self.key)
        self.mem("x is pending", status="pending")
        out = self.cli("brief", "--all")
        for s in ("P1", "add login page", "1 memory(ies) waiting", "next: tests"):
            self.assertIn(s, out)

    def test_claude_md_project_and_global(self):
        m = self.mem("Run make lint before committing", type="lesson")
        p = care.claude_md(m)
        self.assertEqual(p, self.proj / "CLAUDE.md")
        care.claude_md(m)  # twice: still one line
        text = p.read_text()
        self.assertEqual(text.count("make lint"), 1)
        self.assertIn(care.HEAD, text)
        g = store.write("User prefers short answers", "preference", "shared/global", "m", "")
        self.assertEqual(care.claude_md(g), self.root / "cc" / "CLAUDE.md")
        # an existing file keeps its content; our lines stay together under the heading
        (self.proj / "CLAUDE.md").write_text("# Project\nrules\n\n" + care.HEAD + "\n- old\n\n## Other\ntext\n")
        care.claude_md(self.mem("Second lesson here", type="lesson"))
        lines = (self.proj / "CLAUDE.md").read_text().splitlines()
        self.assertEqual(lines[lines.index(care.HEAD) + 2], "- Second lesson here")
        self.assertIn("## Other", lines)
        self.assertEqual(lines[:2], ["# Project", "rules"])

    def test_cli_approve_claude_md(self):
        m = self.mem("Use uv for installs", type="lesson", status="pending")
        self.assertIn("CLAUDE.md", self.cli("approve", m["id"][-6:], "--claude-md"))
        self.assertIn("Use uv for installs", (self.proj / "CLAUDE.md").read_text())


class TestBackupDoctorRestart(CareBase):
    def test_backup_due_and_rotation(self):
        self.mem("something to back up")
        cfg = config.load()
        cfg["backup"]["keep"] = 2
        p = care.backup(cfg)
        self.assertTrue(p and zipfile.is_zipfile(p))
        self.assertIsNone(care.backup(cfg), "not due again within every_days")
        d = care.backup_dir(cfg)
        for day in ("2000-01-01", "2000-01-02", "2000-01-03"):
            (d / f"claudebrain-export-{day}.zip").write_bytes(b"x")
        care.backup(cfg, force=True)
        self.assertEqual(len(care.backups(cfg)), 2)
        self.assertTrue(p.exists(), "the newest backup is kept")
        self.assertIn("backup written", self.cli("backup"))

    def test_doctor_runs(self):
        cache.refresh(self.db)
        levels = {n: lv for lv, n, _ in care.doctor(config.load(), self.db)}
        self.assertEqual(levels["python"], "ok")
        self.assertEqual(levels["Claude Code hooks"], "fail")  # empty Claude config folder
        with self.assertRaises(SystemExit):
            self.cli("doctor")

    def test_code_change_restart_keeps_sessions(self):
        b = self.brain()
        b.context({"cwd": str(self.proj), "session": "s1", "model": "m", "query": "hi", "recall": True})
        self.assertFalse(b.code_changed())
        b.code = "old"
        self.assertTrue(b.code_changed())
        b2 = self.brain()  # the new daemon: the session is still open
        self.assertEqual([s["session"] for s in b2.eps.open_sessions()], ["s1"])
        self.assertFalse((config.home() / "run" / "restart.json").exists())


class TestUiApi(CareBase):
    def test_actions_bulk_add_tasks(self):
        b = self.brain()
        m = self.mem("cache lives in ~/.cache", status="pending")
        r = b.review({"id": m["id"], "action": "importance", "importance": 0.9})
        r = b.review({"id": r["id"], "action": "type", "type": "procedure"})
        r = b.review({"id": r["id"], "action": "expires", "expires": "2030-01-01"})
        row = b.memories({"status": "pending"})["memories"][0]
        self.assertEqual((row["importance"], row["type"], row["expires"]), (0.9, "procedure", "2030-01-01"))
        with self.assertRaises(ValueError):
            b.review({"id": r["id"], "action": "claude_md"})  # not approved yet
        x = self.mem("second pending", status="pending")
        res = b.bulk({"ids": [r["id"], x["id"], "NOPE"], "action": "approve"})
        self.assertEqual((res["done"], len(res["errors"])), (2, 1))
        self.assertEqual(b.memories({"status": "pending"})["memories"], [])
        b.add({"text": "the user likes tables", "type": "preference", "scope": "shared/global"})
        self.assertEqual(len(b.memories({"type": "preference", "project": "-"})["memories"]), 1)
        self.assertEqual(b.memories({"query": "tables"})["memories"][0]["body"], "the user likes tables")
        t = b.tasks_api({"project": self.key, "action": "add", "text": "ship it"})["tasks"]
        self.assertEqual(b.tasks_api({"project": self.key, "action": "done", "id": t[0]["id"]})["tasks"], [])
        self.assertTrue(b.overview({})["projects"])
        self.assertTrue(b.doctor({})["checks"])
        with self.assertRaises(ValueError):
            b.review({"id": "x/../y", "action": "approve"})



class TestSettings(CareBase):
    def test_write_keeps_comments_and_validates(self):
        cf = config.home() / "config.toml"
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text("# my notes\n[recall]\nbudget_tokens = 9000  # tuned\n\n[recall.shares]\nshared/local = 0.25\n"
                      .replace("shared/local", '"shared/local"'))
        config.save_settings([{"section": "recall", "key": "budget_tokens", "value": "15000"},
                              {"section": "daemon", "key": "notify", "value": False},
                              {"section": "sync", "key": "drive_dirs", "value": ["/media/x", " ", 'E:/q"t']}])
        text, cfg = cf.read_text(), config.load()
        self.assertIn("# my notes", text)
        self.assertEqual(cfg["recall"]["budget_tokens"], 15000)
        self.assertEqual(cfg["recall"]["shares"]["shared/local"], 0.25)
        self.assertFalse(cfg["daemon"]["notify"])
        self.assertEqual(cfg["sync"]["drive_dirs"], ["/media/x", 'E:/q"t'])
        for bad in ({"section": "recall", "key": "budget_tokens", "value": 5},          # below the limit
                    {"section": "review", "key": "wrong_limit", "value": 2.5},          # not whole
                    {"section": "daemon", "key": "port", "value": 1},                   # not editable here
                    {"section": "lessons", "key": "model", "value": "a\nb = 1"},       # would break the file
                    {"section": "lessons", "key": "verify", "value": "yes"}):
            with self.assertRaises(ValueError):
                config.save_settings([{"section": "daemon", "key": "notify", "value": True}, bad])
        self.assertFalse(config.load()["daemon"]["notify"], "all or nothing: the good change was not written")

    def test_daemon_applies_in_place(self):
        b = self.brain()
        daemon_section = b.cfg["daemon"]
        view = b.settings({"changes": [{"section": "daemon", "key": "idle_timeout_minutes", "value": 45},
                                       {"section": "agents", "key": "per_version", "value": True}]})
        self.assertEqual(daemon_section["idle_timeout_minutes"], 45, "the same dict the background loop holds")
        vals = {(x["section"], x["key"]): x["value"] for x in view["settings"]}
        self.assertTrue(vals[("agents", "per_version")])
        self.assertEqual({x["category"] for x in view["settings"]} >= {"Advanced", "Memory & recall"}, True)
        config.set_per_version(False)  # the old helper still works through the new writer
        self.assertFalse(config.load()["agents"]["per_version"])



class TestStorage(CareBase):
    def test_chosen_folder_moves_and_unplugs(self):
        cfg = config.load()
        disk = self.root / "ext-ssd"
        disk.mkdir()
        res = sync.use_folder(cfg, disk, "ClaudeBrain")  # a new subfolder on any drive
        folder = disk / "ClaudeBrain"
        self.assertEqual((config.load()["sync"]["folder"], res["marker_id"]), (str(folder), config.load()["sync"]["folder_id"]))
        store.write("synced fact", "fact", "shared/global", "m", "")
        self.assertEqual(sync.sync(cfg)["pushed"], 1)
        # the drive comes back under another name / letter: found again by its marker id
        moved = self.root / "mnt2" / "Backup"
        moved.parent.mkdir()
        folder.rename(moved)
        cfg["sync"]["drive_dirs"] = [str(moved.parent)]
        self.assertEqual(sync.targets(cfg), ([moved], ""))
        # unplugged: nothing found, and nothing is created at the old path
        moved.rename(self.root / "elsewhere")
        r = sync.sync(cfg)
        self.assertEqual(r["status"], "folder-missing")
        self.assertFalse(folder.exists())

    def test_two_marked_drives_both_sync(self):
        cfg = config.load()
        a, b = self.root / "pd1", self.root / "pd2"
        for d in (a, b):
            d.mkdir()
            sync.init_drive(cfg, d)
        cfg["sync"]["drive_dirs"] = [str(a), str(b), str(a)]  # the same drive listed twice counts once
        store.write("x", "fact", "shared/global", "m", "")
        r = sync.sync(cfg)
        self.assertEqual((len(r["drives"]), r["pushed"]), (2, 2))

    def test_check_folder_refuses_bad_places(self):
        cfg = config.load()
        (self.root / "afile").write_text("x")
        self.home.mkdir(parents=True, exist_ok=True)
        for path in ("", "relative/dir", self.root / "missing", self.root / "afile", self.home / "sub", self.root):
            if path == self.home / "sub":
                path.mkdir()
            self.assertFalse(sync.check_folder(path, cfg)["ok"], path)
        self.assertTrue(sync.check_folder(self.home / "sub", cfg, for_backup=True)["ok"])
        ok = self.root / "ok"
        ok.mkdir()
        self.assertTrue(sync.check_folder(ok, cfg)["ok"])
        if os.name != "nt" and os.geteuid() != 0:
            ok.chmod(0o500)
            try:
                self.assertIn("can't write", " ".join(sync.check_folder(ok, cfg)["problems"]))
            finally:
                ok.chmod(0o700)
        with self.assertRaises(ValueError):
            sync.use_folder(cfg, ok, "../escape")

    def test_backup_folder_unplugged(self):
        self.mem("x")
        cfg = config.load()
        cfg["backup"]["dir"] = str(self.root / "gone")
        self.assertIsNone(care.backup(cfg))
        self.assertFalse((self.root / "gone").exists(), "never created on its own")
        with self.assertRaises(ValueError):
            care.backup(cfg, force=True)

    def test_storage_api(self):
        b = self.brain()
        d = self.root / "part"
        d.mkdir()
        b.sync_now = lambda d=None: {}  # the page starts a first sync in a thread; not needed here
        self.assertEqual(b.storage({})["mode"], "auto")
        st = b.storage({"action": "use", "path": str(d)})
        self.assertEqual((st["mode"], st["found"]), ("folder", [str(d)]))
        self.assertTrue(b.storage({"action": "browse", "path": str(self.root)})["folders"])
        self.assertTrue(b.storage({"action": "drives"})["drives"])
        b.storage({"action": "backup_dir", "path": str(d)})
        self.assertEqual(b.cfg["backup"]["dir"], str(d))
        self.assertEqual(b.storage({"action": "auto"})["mode"], "auto")



class TestReset(CareBase):
    def test_delete_memories_keeps_settings_and_backup(self):
        self.mem("keep me in the backup")
        config.set_value("recall", "budget_tokens", 9000)
        drive = self.root / "pd"
        drive.mkdir()
        cfg = config.load()
        sync.use_folder(cfg, drive)
        sync.sync(cfg)
        b = self.brain()
        with self.assertRaises(ValueError):
            b.reset({"confirm": "yes"})                          # must type DELETE
        r = b.reset({"confirm": "DELETE"})
        self.assertEqual(list(store.iter_files()), [])
        self.assertIn("keep me in the backup", "".join(
            __import__("zipfile").ZipFile(r["backup"]).read(n).decode(errors="ignore")
            for n in __import__("zipfile").ZipFile(r["backup"]).namelist()))
        self.assertEqual(config.load()["recall"]["budget_tokens"], 9000)  # settings kept
        self.assertEqual(sync.sync(b.cfg)["status"], "off")      # nothing pulled back from the drive
        self.assertEqual(list(store.iter_files()), [])
        self.assertTrue(any(drive.rglob("*.md")))                 # the drive keeps its copy
        self.mem("new life")                                      # rotation never removes the pre-reset zip
        care.backup(dict(b.cfg, backup={"every_days": 7, "keep": 1, "dir": ""}), force=True)
        care.backup(dict(b.cfg, backup={"every_days": 7, "keep": 1, "dir": ""}), force=True)
        self.assertTrue(Path(r["backup"]).exists())
        b.memories({})                                            # the cache works after a reset

    def test_reset_everything_keeps_port(self):
        self.mem("x")
        config.set_value("recall", "budget_tokens", 9000)
        port = config.load()["daemon"]["port"]
        r = care.reset(config.load(), everything=True)
        cfg = config.load()
        self.assertEqual((cfg["recall"]["budget_tokens"], cfg["daemon"]["port"], cfg["sync"]["enabled"]),
                         (config.DEFAULTS["recall"]["budget_tokens"], port, False))
        self.assertEqual(cfg["sync"]["drive_marker"], config.DEFAULTS["sync"]["drive_marker"])
        self.assertTrue(list(self.home.glob("config.toml.before-reset-*")))
        self.assertTrue(r["settings_reset"])

    def test_missing_backup_folder_deletes_nothing(self):
        self.mem("precious")
        cfg = config.load()
        cfg["backup"]["dir"] = str(self.root / "unplugged")
        with self.assertRaises(ValueError):
            care.reset(cfg)
        self.assertEqual(len(list(store.iter_files())), 1)


if __name__ == "__main__":
    unittest.main()
