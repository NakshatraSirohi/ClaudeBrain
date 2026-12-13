"""Saved prompts: store, matching, the `prompt` command, sync/export. Run: python -m unittest discover -s tests"""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claudebrain import archive, cli, config, prompts, server, sync  # noqa: E402
from tests.test_core import Base  # noqa: E402


class TestPrompts(Base):
    def setUp(self):
        super().setUp()
        self.audit = prompts.save("Code audit", "Audit this code for bugs.", "review a module for bugs and security")
        self.sec = prompts.save("Security audit", "Look for injection and secrets.", "find security holes")
        prompts.save("Release notes", "Write release notes from git log.", "summarise changes for a release")

    def cli(self, *argv):
        out = io.StringIO()
        with mock.patch.object(server, "client", side_effect=OSError("no daemon")), contextlib.redirect_stdout(out):
            cli.main(["prompt", *argv])
        return out.getvalue()

    def test_own_folder_and_unique_titles(self):
        self.assertTrue((config.home() / "prompts" / f"{self.audit['id']}.json").is_file())
        self.assertFalse((config.home() / "shared").exists())  # never in memory folders
        with self.assertRaisesRegex(ValueError, "already exists"):
            prompts.save("CODE AUDIT", "x")
        prompts.save("code audit", "Audit v2.", "", self.audit["id"])  # renaming itself is fine
        self.assertEqual(prompts.get(self.audit["id"])["body"], "Audit v2.")
        with self.assertRaises(ValueError):
            prompts.save("", "x")

    def test_delete_leaves_tombstone(self):
        prompts.delete(self.sec["id"])
        self.assertNotIn("Security audit", [p["title"] for p in prompts.all_()])
        self.assertTrue(json.loads((config.home() / "prompts" / f"{self.sec['id']}.json").read_text())["deleted"])
        prompts.save("Security audit", "new one")  # its title is free again

    def test_match(self):
        self.assertEqual([p["title"] for p in prompts.match("code AUDIT")], ["Code audit"])  # exact title wins
        self.assertEqual({p["title"] for p in prompts.match("audit")}, {"Code audit", "Security audit"})  # ask
        self.assertEqual([p["title"] for p in prompts.match("notes for the release")], ["Release notes"])
        self.assertEqual(prompts.match("translate to french"), [])

    def test_cli(self):
        self.assertIn("- Code audit: review a module", self.cli("--list"))
        out = self.cli("--use", "code", "audit", "--", "focus", "on", "src/api")
        self.assertTrue(out.startswith("USE PROMPT: Code audit\n\nAudit this code for bugs."))
        self.assertIn("Extra instructions for this run:\nfocus on src/api", out)
        out = self.cli("--use", "audit")
        self.assertTrue(out.startswith("PICK PROMPT: 2 saved prompts match"))
        self.assertIn("Look for injection and secrets.", out)  # shown as-is
        with self.assertRaises(SystemExit):
            self.cli("--use", "translate", "french")

    def test_synced_and_exported(self):
        self.assertIn(f"prompts/{self.audit['id']}.json", sync.files(config.home()))
        z = archive.export(self.root)
        self._as(self.root / "other")
        archive.import_(z)
        self.assertEqual(len(prompts.all_()), 3)


if __name__ == "__main__":
    unittest.main()
