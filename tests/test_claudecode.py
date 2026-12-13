"""Claude Code hooks end to end: a real daemon in a temp home, each hook run as Claude Code runs it."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestClaudeHooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = Path(cls.tmp.name) / "home"
        cls.proj = Path(cls.tmp.name) / "proj"
        cls.proj.mkdir(parents=True)
        cls.home.mkdir()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        (cls.home / "config.toml").write_text(
            f"[daemon]\nport = {port}\nnotify = false\n[embed]\nenabled = false\n[consolidate]\nenabled = false\n[lessons]\nclaude_cli = false\n"
            "[sync]\ndrive_marker = \".claudebrain-root-test\"\n")  # never sync with a real pendrive
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDEBRAIN_") and k != "CLAUDE_PID"} | {
            "CLAUDEBRAIN_HOME": str(cls.home), "PYTHONPATH": str(ROOT)}
        cls.sid = "sess-1"
        cls.start_out = cls.hook({"hook_event_name": "SessionStart", "source": "startup"})  # starts the daemon

    @classmethod
    def tearDownClass(cls):
        try:  # stop only the daemon this test started
            os.kill(json.loads((cls.home / "run" / "daemon.json").read_text())["pid"], 15)
            time.sleep(0.3)
        except (OSError, ValueError, KeyError):
            pass
        cls.tmp.cleanup()

    @classmethod
    def hook(cls, d: dict) -> subprocess.CompletedProcess:
        d = {"session_id": cls.sid, "cwd": str(cls.proj), "transcript_path": "/nonexistent"} | d
        return subprocess.run([sys.executable, "-m", "claudebrain.claudecode"], input=json.dumps(d), env=cls.env,
                              capture_output=True, text=True, timeout=30)

    def session(self) -> dict:
        return json.loads(next(p for p in self.home.rglob("*.json") if p.stem == self.sid).read_text())

    def test_1_session_start_runs_daemon(self):
        self.assertEqual(self.start_out.returncode, 0, self.start_out.stderr)
        self.assertEqual(self.start_out.stderr, "")
        self.assertTrue((self.home / "run" / "daemon.json").exists())

    def test_2_prompt_recorded(self):
        self.hook({"hook_event_name": "UserPromptSubmit", "prompt": "/brain status"})  # commands stay out
        r = self.hook({"hook_event_name": "UserPromptSubmit", "prompt": "fix the build in main.c"})
        self.assertEqual(r.stderr, "")
        self.assertIn("fix the build in main.c", self.session()["queries"])
        self.assertNotIn("/brain status", self.session()["queries"])
        self.hook({"hook_event_name": "UserPromptSubmit", "prompt": "/brain prompt --use code audit"})  # saved prompt: real work
        self.assertIn("/brain prompt --use code audit", self.session()["queries"])

    def test_3_checkpoint_and_undo(self):
        f = self.proj / "a.txt"
        f.write_text("old\n")
        tin = {"file_path": str(f), "old_string": "old", "new_string": "new"}
        r = self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": tin, "tool_use_id": "t1"})
        self.assertEqual(r.stderr, "")
        f.write_text("new\n")
        r = self.hook({"hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_input": tin, "tool_use_id": "t1",
                       "tool_response": {"filePath": str(f)}})
        self.assertEqual(r.stderr, "")
        self.assertEqual(self.session()["events"][-1]["tool"], "Edit")
        u = subprocess.run([sys.executable, "-m", "claudebrain", "undo"], cwd=self.proj,
                           env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(f.read_text(), "old\n", u.stdout + u.stderr)

    def test_4_failed_tool_logged(self):
        r = self.hook({"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
                       "tool_input": {"command": "make"}, "tool_use_id": "t2", "error": "exit 2: no rule"})
        self.assertEqual(r.stderr, "")
        e = self.session()["events"][-1]
        self.assertFalse(e["ok"])
        self.assertIn("no rule", e["error"])

    def test_5_stop_records_reply(self):
        r = self.hook({"hook_event_name": "Stop", "last_assistant_message": "Build fixed: missing include."})
        self.assertEqual(r.stderr, "")
        self.assertIn("Build fixed: missing include.", [m["text"] for m in self.session()["transcript"]])

    def test_5b_stop_reads_transcript_file(self):
        t = self.proj.parent / "t.jsonl"
        t.write_text("\n".join(json.dumps(x) for x in [
            {"message": {"role": "user", "content": "hi"}},
            {"message": {"role": "assistant", "content": [{"type": "text", "text": "from the file"}]}}]))
        sys.path.insert(0, str(ROOT))
        from claudebrain.claudecode import last_reply
        self.assertEqual(last_reply({"transcript_path": str(t)}), "from the file")

    def test_5c_model_for_background_jobs(self):
        """Hooks carry no model name: Stop reads it from the transcript; jobs then run `claude -p --model` with it."""
        t = self.proj.parent / "m.jsonl"
        t.write_text("\n".join(json.dumps(x) for x in [
            {"message": {"role": "assistant", "model": "claude-opus-5-5", "content": "a"}},
            {"message": {"role": "assistant", "model": "<synthetic>", "content": "b"}}, "not a dict"]))
        sys.path.insert(0, str(ROOT))
        from claudebrain import config
        from claudebrain.claudecode import model_of
        self.assertEqual(model_of({"transcript_path": str(t)}), "claude-opus-5-5")
        cfg = {"profiles": {}, "lessons": {"model": "", "last_model": "claude-opus-5-5"}}
        self.assertEqual(config.model_name(cfg, "default"), "claude-opus-5-5")
        cfg["lessons"]["model"] = "pinned"
        self.assertEqual(config.model_name(cfg, "default"), "pinned")  # config.toml wins

    def test_5d_desktop_chat_bridge(self):
        """Chat tab: stdio MCP -> daemon /mcp/global; memories saved there go to Desktop's own folder."""
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": "remember", "arguments": {"text": "user likes short answers"}}}]
        r = subprocess.run([sys.executable, "-m", "claudebrain.mcp_stdio"], env=self.env, capture_output=True, text=True,
                           input="\n".join(map(json.dumps, lines)) + "\nnot json\n", timeout=30)
        out = [json.loads(x) for x in r.stdout.splitlines()]
        self.assertEqual([o["id"] for o in out], [1, 2, None])  # no answer to the notification
        self.assertIn("recall", out[0]["result"]["instructions"])
        self.assertIn("Desktop memory", out[1]["result"]["content"][0]["text"])
        saved = [p for p in self.home.rglob("*.md") if "user likes short answers" in p.read_text()]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].relative_to(self.home).parts[0], "desktop")

    def test_5e_background_jobs_via_claude_cli(self):
        """Jobs run `claude -p` with no tools, MCP or settings, and our hooks switched off."""
        sys.path.insert(0, str(ROOT))
        from claudebrain import lessons
        fake = self.proj.parent / "bin"
        fake.mkdir(exist_ok=True)
        (fake / "claude").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$0.args"\necho "hooks=$CLAUDEBRAIN_NO_HOOKS"\n'
                                     'cat\n')
        (fake / "claude").chmod(0o755)
        cfg = {"profiles": {},
               "lessons": {"model": "", "last_model": "claude-haiku-5-5"}}
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{fake}:{old}"
        try:
            self.assertTrue(lessons.healthy(cfg))
            out = lessons.chat(cfg, "default", [{"role": "system", "content": "SYS"}, {"role": "user", "content": "Q"}])
        finally:
            os.environ["PATH"] = old
        self.assertEqual(out.split(), ["hooks=1", "Q"])
        args = (fake / "claude.args").read_text().splitlines()
        for flag in ("-p", "--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--system-prompt") + 1], "SYS")
        self.assertEqual(args[args.index("--model") + 1], "claude-haiku-5-5")

    def test_5f_each_model_is_its_own_agent(self):
        """Opus and Haiku keep their own local/global memory (profile/*); shared/* stays common."""
        def run(sid, model):
            t = self.proj.parent / f"{sid}.jsonl"
            t.write_text(json.dumps({"message": {"role": "assistant", "model": model, "content": "ok"}}))
            base = {"session_id": sid, "transcript_path": str(t)}
            self.hook(base | {"hook_event_name": "UserPromptSubmit", "prompt": f"task for {model}"})
            self.hook(base | {"hook_event_name": "Stop", "last_assistant_message": f"done by {model}"})
            self.hook(base | {"hook_event_name": "SessionEnd", "reason": "exit"})
        run("s-opus", "claude-opus-5-5")
        run("s-haiku", "claude-haiku-5-5")
        handoffs = {p.parts[p.parts.index("profiles") + 1]: p.read_text()
                    for p in (self.home / "profiles").rglob("handoff/*.md")}
        self.assertIn("task for claude-opus-5-5", handoffs.get("opus", ""))
        self.assertIn("task for claude-haiku-5-5", handoffs.get("haiku", ""))
        self.assertNotIn("opus", handoffs.get("haiku", ""))
        # a new session with no reply yet belongs to the agent last seen (haiku), also after a daemon restart
        cur = json.loads((self.home / "run" / "current.json").read_text())
        self.assertEqual(cur["profile"], "haiku")
        self.hook({"hook_event_name": "SessionStart", "session_id": "s-new", "source": "startup"})
        s = json.loads(next(p for p in self.home.rglob("s-new.json")).read_text())
        self.assertEqual(s["profile"], "haiku")

    def test_5h_wrong_agent_guess_is_corrected(self):
        """Start guessed (last agent seen); the first tool call reveals another model: its block is delivered."""
        t = self.proj.parent / "swap.jsonl"
        t.write_text("")
        base = {"session_id": "s-swap", "transcript_path": str(t)}
        self.hook(base | {"hook_event_name": "UserPromptSubmit", "prompt": "seed"})  # profile = agent last seen
        self.hook(base | {"hook_event_name": "SessionStart", "source": "startup"})
        # first turn: Claude Code writes the assistant lines only at the end, so tool hooks see no model yet
        r = self.hook(base | {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "x"},
                              "tool_use_id": "t9", "tool_response": "ok"})
        self.assertNotIn("Memory for agent", r.stdout)
        t.write_text(json.dumps({"message": {"role": "assistant", "model": "claude-fable-5-2", "content": []}}))
        self.hook(base | {"hook_event_name": "Stop", "last_assistant_message": "done"})  # model known: swap queued
        r = self.hook(base | {"hook_event_name": "UserPromptSubmit", "prompt": "second prompt"})
        self.assertIn("Memory for agent fable", r.stdout)  # delivered with the next prompt
        r = self.hook(base | {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "x"},
                              "tool_use_id": "t10", "tool_response": "ok"})
        self.assertNotIn("Memory for agent", r.stdout)  # delivered once
        s = json.loads(next(p for p in self.home.rglob("s-swap.json")).read_text())
        self.assertEqual(s["profile"], "fable")

    def test_5i_command_runs_are_not_recorded(self):
        base = {"session_id": "s-cmd", "transcript_path": str(self.proj.parent / "none.jsonl")}
        self.hook(base | {"hook_event_name": "UserPromptSubmit", "prompt": "/brain status"})
        self.hook(base | {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"},
                          "tool_use_id": "c1", "tool_response": "x"})
        self.hook(base | {"hook_event_name": "Stop", "last_assistant_message": "profile : opus"})
        self.assertFalse(list(self.home.rglob("s-cmd.json")), "command turn was recorded")
        self.hook(base | {"hook_event_name": "UserPromptSubmit", "prompt": "a real request"})  # mark cleared
        self.hook(base | {"hook_event_name": "Stop", "last_assistant_message": "done"})
        self.assertTrue(list(self.home.rglob("s-cmd.json")), "normal turn after a command was lost")

    def test_5n_plan_mode_plan_is_saved(self):
        plan = "1. Add the parser in src/parse.py\n2. Wire it into main.py\n3. Add tests for empty and bad input"
        self.hook({"hook_event_name": "PostToolUse", "tool_name": "ExitPlanMode", "tool_input": {"plan": plan},
                   "tool_use_id": "p1", "tool_response": "ok"})
        self.assertTrue([f for f in self.home.rglob("*.md") if "Wire it into main.py" in f.read_text()])

    def test_5o_id_file_marks_the_project(self):
        sys.path.insert(0, str(ROOT))
        from claudebrain import project
        d = self.proj.parent / "idproj"
        (d / "sub").mkdir(parents=True)
        (d / ".claudebrain-id").write_text(json.dumps({"id": "abc", "key": "idproj-123"}))
        self.assertEqual(project.find_root(d / "sub"), d)
        self.assertEqual(project.read_id(d)["key"], "idproj-123")

    def test_5j_model_hint_from_claude_flag(self):
        sys.path.insert(0, str(ROOT))
        from claudebrain import claudecode
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)", "--model", "sonnet"])
        old = os.environ.get("CLAUDE_PID")
        time.sleep(0.5)  # until exec, /proc shows the parent's command line
        try:
            os.environ["CLAUDE_PID"] = str(p.pid)
            self.assertEqual(claudecode.model_hint(), "claude-sonnet")
            os.environ["CLAUDE_PID"] = "999999999"
            self.assertEqual(claudecode.model_hint(), "")
        finally:
            p.kill()
            p.wait()
            os.environ.pop("CLAUDE_PID") if old is None else os.environ.__setitem__("CLAUDE_PID", old)

    def test_5k_agents_per_version_toggle(self):
        sys.path.insert(0, str(ROOT))
        from claudebrain import config
        c = {"profiles": {}, "agents": {"per_version": True}}
        for m, want in (("claude-opus-5-5", "opus-5-5"), ("claude-opus-4-8-20260101", "opus-4-8"),
                        ("claude-fable-5-2", "fable-5-2"), ("claude-haiku", "haiku"),
                        ("claude-opus-5-5[1m]", "opus-5-5")):
            self.assertEqual(config.profile_for(c, m), want)
        self.assertEqual(config.profile_for({"profiles": {}}, "claude-opus-5-5"), "opus")
        self.assertEqual(config.profile_for({"profiles": {"o": {"match": ["claude/claude-opus-5-5"]}}},
                                            "claude-opus-5-5[1m]"), "o")
        cli = [sys.executable, "-P", "-m", "claudebrain", "agents"]
        env = os.environ | {"CLAUDEBRAIN_HOME": str(self.home), "PYTHONPATH": str(ROOT)}
        try:
            r = subprocess.run(cli + ["version"], env=env, cwd=ROOT, capture_output=True, text=True)
            self.assertIn("model version", r.stdout)
            t = self.proj.parent / "pv.jsonl"
            t.write_text(json.dumps({"message": {"role": "assistant", "model": "claude-opus-5-5", "content": []}}))
            self.hook({"hook_event_name": "Stop", "session_id": "s-pv", "transcript_path": str(t),
                       "last_assistant_message": "hi"})  # running daemon, no restart
            s = json.loads(next(p for p in self.home.rglob("s-pv.json")).read_text())
            self.assertEqual(s["profile"], "opus-5-5")
        finally:
            r = subprocess.run(cli + ["family"], env=env, cwd=ROOT, capture_output=True, text=True)
            self.assertIn("model family", r.stdout)
        self.assertIn("port", (self.home / "config.toml").read_text())  # rest of the file kept

    def test_5l_second_daemon_leaves_live_sessions_alone(self):
        self.hook({"hook_event_name": "UserPromptSubmit", "session_id": "s-live", "prompt": "keep me open"})
        live = self.home / "run" / "sessions" / "s-live.json"
        self.assertTrue(live.exists())
        r = subprocess.run([sys.executable, "-P", "-m", "claudebrain", "serve"], capture_output=True, text=True, timeout=30,
                           env=os.environ | {"CLAUDEBRAIN_HOME": str(self.home), "PYTHONPATH": str(ROOT)})
        self.assertIn("already running", r.stderr)
        self.assertTrue(live.exists(), "losing daemon closed a live session")

    def test_5m_mcp_tool_acts_for_the_calling_session(self):
        other = self.proj.parent / "other-proj"
        other.mkdir(exist_ok=True)
        self.hook({"hook_event_name": "UserPromptSubmit", "session_id": "s-a", "prompt": "work in A"})
        self.hook({"hook_event_name": "UserPromptSubmit", "session_id": "s-b", "prompt": "work in B", "cwd": str(other)})
        # session A (self.proj) now calls remember while B was the latest hook
        self.hook({"hook_event_name": "PreToolUse", "session_id": "s-a", "tool_name": "mcp__claudebrain__remember",
                   "tool_input": {"text": "A fact"}, "tool_use_id": "m1"})
        cur = json.loads((self.home / "run" / "current.json").read_text())
        self.assertEqual(Path(cur["cwd"]).resolve(), self.proj.resolve())

    def test_5p_off_switch_pauses_hooks_but_keeps_undo(self):
        """Off: no memory and nothing recorded, by every hook; undo copies go on (keep_undo default)."""
        sys.path.insert(0, str(ROOT))
        cfgp = self.home / "config.toml"
        before = cfgp.read_text()
        try:
            cfgp.write_text(before + "[switch]\noff = true\nuntil = 0\n")
            n = len(self.session()["transcript"])
            for d in ({"hook_event_name": "UserPromptSubmit", "prompt": "secret thing while off"},
                      {"hook_event_name": "Stop", "last_assistant_message": "reply while off"},
                      {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "tool_input": {"command": "x"},
                       "tool_use_id": "off1", "error": "boom"}):
                r = self.hook(d)
                self.assertEqual((r.stdout, r.stderr), ("", ""))
            self.assertEqual(len(self.session()["transcript"]), n)
            self.assertNotIn("secret thing while off", json.dumps(self.session()))
            f = self.proj / "off.txt"
            f.write_text("before\n")
            tin = {"file_path": str(f), "old_string": "before", "new_string": "after"}
            self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": tin, "tool_use_id": "off2"})
            f.write_text("after\n")
            subprocess.run([sys.executable, "-m", "claudebrain", "undo"], cwd=self.proj, env=self.env,
                           capture_output=True, text=True, timeout=30)
            self.assertEqual(f.read_text(), "before\n")  # the undo copy was made while off
            cfgp.write_text(before + "[switch]\noff = true\nuntil = 0\nundo = false\n")  # undo switched off too
            self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": tin, "tool_use_id": "off3"})
            f.write_text("after\n")
            u = subprocess.run([sys.executable, "-m", "claudebrain", "undo"], cwd=self.proj, env=self.env,
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(f.read_text(), "after\n", u.stdout)
        finally:
            cfgp.write_text(before)

    def test_5g_home_folder_is_never_a_parent_project(self):
        sys.path.insert(0, str(ROOT))
        from claudebrain import project
        home = self.proj.parent / "fakehome"
        sub = home / "work" / "app"
        sub.mkdir(parents=True, exist_ok=True)
        (home / ".claudebrain-id").write_text('{"id": "x", "key": "home-x"}')
        old = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            self.assertEqual(project.find_root(sub), sub.resolve())   # not swallowed by ~
            self.assertEqual(project.find_root(home), home.resolve())  # working in ~ itself still works
            faketmp = self.proj.parent / "faketmp"
            (faketmp / "job").mkdir(parents=True, exist_ok=True)
            (faketmp / ".claudebrain-id").write_text('{"id": "y", "key": "tmp-y"}')
            saved, tempfile.tempdir = tempfile.tempdir, str(faketmp)  # a stray ID file in the temp folder
            try:
                self.assertEqual(project.find_root(faketmp / "job"), (faketmp / "job").resolve())
            finally:
                tempfile.tempdir = saved
        finally:
            os.environ["HOME"] = old

    def test_6_precompact_writes_handoff(self):
        r = self.hook({"hook_event_name": "PreCompact", "trigger": "manual"})
        self.assertEqual(r.stderr, "")
        self.assertTrue(list(self.home.rglob("*handoff*")), "no handoff written")
        self.hook({"hook_event_name": "UserPromptSubmit", "prompt": "after compact"})  # a new episode
        self.assertEqual(self.hook({"hook_event_name": "SessionEnd", "reason": "exit"}).stderr, "")

    def test_7_no_daemon_never_blocks(self):
        env = self.env | {"CLAUDEBRAIN_HOME": str(self.proj.parent / "empty")}
        r = subprocess.run([sys.executable, "-m", "claudebrain.claudecode"], env=env, capture_output=True, text=True,
                           input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                             "tool_input": {"command": "ls"}}), timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")


class TestHookHttp(unittest.TestCase):
    """call()/healthy() against a stub server: token sent, JSON back, HTTP errors raise OSError."""
    def setUp(self):
        import http.server
        import threading
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        (home / "run").mkdir()
        (home / "run" / "token").write_text("tok\n")
        seen = self.seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._reply(200, b"{}")

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, self.headers.get("Authorization"), json.loads(data)))
                self._reply(500, b"{}") if self.path == "/api/fail" else self._reply(200, b'{"ok": 1}')

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        (home / "run" / "daemon.json").write_text(json.dumps({"port": self.srv.server_address[1]}))
        self.old = os.environ.get("CLAUDEBRAIN_HOME")
        os.environ["CLAUDEBRAIN_HOME"] = str(home)
        sys.path.insert(0, str(ROOT))
        from claudebrain import claudecode
        self.cc = claudecode

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        if self.old is None:
            os.environ.pop("CLAUDEBRAIN_HOME", None)
        else:
            os.environ["CLAUDEBRAIN_HOME"] = self.old
        self.tmp.cleanup()

    def test_call_and_health(self):
        self.assertEqual(self.cc.call("/api/x", {"a": 1}), {"ok": 1})
        self.assertEqual(self.seen, [("/api/x", "Bearer tok", {"a": 1})])
        self.assertTrue(self.cc.healthy())
        with self.assertRaises(OSError):
            self.cc.call("/api/fail")
        self.srv.shutdown()
        self.srv.server_close()
        self.assertFalse(self.cc.healthy())

    def test_model_hint_without_pid(self):
        env = os.environ.pop("CLAUDE_PID", None)
        try:
            self.assertEqual(self.cc.model_hint(), "")
        finally:
            if env is not None:
                os.environ["CLAUDE_PID"] = env


if __name__ == "__main__":
    unittest.main()
