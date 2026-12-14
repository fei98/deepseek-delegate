"""Offline regression tests. Never call a model or use an existing project's state."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import context_store as ctx
import delegate


def events(sid="ses_test1", count=120):
    def event(kind, **data):
        return json.dumps({"sessionID": sid, "type": kind, "part": data})
    tokens = dict(input=count, output=14, reasoning=2, cache=dict(read=19, write=5))
    return "\n".join([event("step_start"), event("tool_use", text="hidden"),
                      event("step_finish", id="one", tokens=tokens),
                      event("step_finish", id="one", tokens=tokens),
                      event("text", text="OK"), event("step_finish", id="two",
                      tokens=dict(tokens, input=count + 100))])


class TestDelegate(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "demo.txt").write_bytes(b"original")
        self.real_preflight = delegate.preflight
        self.calls = []
        self.answer = events()
        for p in (patch.dict(os.environ, CODEX_HOME=str(self.root / "state")),
                  patch.object(tempfile, "tempdir", str(self.root)),
                  patch.object(delegate, "binary", return_value="mock"),
                  patch.object(delegate, "preflight", return_value="mock 2.5.1"),
                  patch.object(delegate, "invoke", side_effect=self.invoke)):
            p.start()
            self.addCleanup(p.stop)

    def invoke(self, exe, stage, args, timeout):
        self.assertEqual(args[args.index("--model")+1], "deepseek/deepseek-flash")
        self.assertNotIn("--continue", args)
        self.assertNotIn("--auto", args)
        self.assertIn("--standalone", args)
        self.assertEqual(args[args.index("--format")+1], "json")
        self.calls.append((stage, args, (stage / "TASK.txt").read_text(encoding="utf8")))
        if callable(self.answer):
            return self.answer(stage)
        return self.answer

    def cli(self, *flags, data="test"):
        with patch.object(sys, "argv", ["delegate.py", *flags]), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(data.encode()))), \
                patch.object(Path, "cwd", return_value=self.project):
            return delegate.main()

    def test_flash_preflight(self):
        cfg = delegate.config([], [])
        for action in ("integration.use", "provider.use"):
            grants = [p["resource"] for p in cfg["policies"]
                      if p["action"] == action and p["effect"] == "allow"]
            self.assertEqual(grants, ["deepseek"])
        sources = json.dumps([{"type": "document", "info": {"providers": {
            "deepseek": {"settings": {"baseURL": "https://api.deepseek.com/v1"}}}}},
            {"type": "document", "info": cfg}])
        version = "opencode v2.5.1"
        for models in ("", "deepseek/deepseek-v4-pro", delegate.MODEL):
            with patch.object(delegate, "invoke", side_effect=[version, sources, models]):
                if models == delegate.MODEL:
                    self.assertEqual(self.real_preflight("mock", self.root, cfg), version)
                else:
                    with self.assertRaisesRegex(ValueError, "Flash unavailable"):
                        self.real_preflight("mock", self.root, cfg)

    def test_usage(self):
        sid, answer, usage, ok = ctx.parse_events(events())
        self.assertTrue(ok)
        self.assertEqual((sid, answer, usage["steps"], usage["total"], usage["last_step"]),
                         ("ses_test1", "OK", 2, 420, 260))
        self.assertEqual(usage["cache_read"], 38)
        self.assertFalse(ctx.parse_events(events(), "ses_wrong")[-1])
        self.assertFalse(ctx.parse_events(events() + '\n{"type":"error"}')[-1])

    def test_resume_current_files_and_concurrency(self):
        def edit(stage):
            p = stage / "files/demo.txt"
            self.assertEqual(p.read_bytes(), b"original")
            p.write_bytes(b"candidate")
            with self.assertRaisesRegex(ValueError, "already running"):
                self.cli("--topic", "one", "--write", "demo.txt")
            return events()
        self.answer = edit
        out = self.cli("--topic", "one", "--write", "demo.txt")
        self.assertEqual((Path(out["output"]) / "files/demo.txt").read_bytes(), b"candidate")
        self.assertEqual((self.project / "demo.txt").read_bytes(), b"original")
        (self.project / "demo.txt").write_bytes(b"reviewed")
        def repair(stage):
            self.assertEqual((stage / "files/demo.txt").read_bytes(), b"reviewed")
            return events()
        self.answer = repair
        self.cli("--topic", "one", "--write", "demo.txt")
        self.assertEqual(self.calls[0][0], self.calls[1][0])
        self.assertFalse(self.calls[1][0].exists())
        self.assertIn("ses_test1", self.calls[1][1])
        self.assertEqual(self.cli("--status")["known_tokens"]["total"], 840)

    def test_resets(self):
        for flags, expected in [((), "new"), (("--fresh",), "fresh"),
                                (("--read", "demo.txt"), "scope-reset"),
                                (("--write", "demo.txt"), "scope-reset"),
                                (("--write", "demo.txt", "--budget", "32990"), "budget-reset")]:
            out = self.cli("--topic", "one", *flags)
            self.assertEqual(out["forecast"]["route"], expected)
            self.assertNotIn("--session", self.calls[-1][1])
        self.cli("--close", "one")
        self.assertEqual(self.cli("--status")["sessions"], [])
        self.assertEqual(self.cli()["forecast"]["route"], "isolated")

    def test_notes_and_project_isolation(self):
        self.cli("--remember", "rules", data="approved fact")
        self.cli("--remember", "other", data="not selected")
        self.assertEqual(self.cli("--show", "rules")["note"], "approved fact")
        self.cli("--topic", "one", "--memory", "rules")
        self.assertIn("approved fact", self.calls[-1][2])
        self.assertNotIn("not selected", self.calls[-1][2])
        self.cli("--remember", "rules", data="revised fact")
        result = self.cli("--topic", "one", "--memory", "rules")
        self.assertEqual(result["forecast"]["route"], "scope-reset")
        self.cli("--forget", "rules")
        with self.assertRaises(ValueError):
            self.cli("--show", "rules")
        self.project = self.root / "other"
        self.project.mkdir()
        self.assertFalse(self.cli("--status")["notes"])
        self.assertEqual(self.cli("--status")["runs"], 0)
        self.cli("--topic", "one")
        self.assertNotIn("--session", self.calls[-1][1])

    def test_incomplete_and_failures(self):
        self.answer = '{"sessionID":"ses_test1","type":"text","part":{"text":"OK"}}'
        self.cli("--topic", "one")
        self.assertEqual(self.cli("--topic", "one")["forecast"]["route"], "usage-reset")
        self.answer = events() + '\n{"type":"error"}'
        with self.assertRaises(ValueError):
            self.cli("--topic", "one")
        self.assertEqual(self.cli("--status")["incomplete_runs"], 3)
        self.assertFalse(self.cli("--status")["sessions"])

    def test_no_unapproved_writes(self):
        for mode in ("unexpected", "readonly", "deletion", "timeout"):
            def mutate(stage):
                p = stage / "files/demo.txt"
                if mode == "timeout":
                    raise delegate.subprocess.TimeoutExpired("stub", 1)
                if mode == "deletion":
                    p.unlink()
                else:
                    (p if mode == "readonly" else stage / "files/other").write_bytes(b"unsafe")
                return events()
            self.answer = mutate
            with self.assertRaises((ValueError, delegate.subprocess.TimeoutExpired)):
                self.cli("--topic", "one", "--read", "demo.txt")
            self.assertFalse(self.calls[-1][0].exists())
            self.assertFalse(self.cli("--status")["sessions"])
            self.assertEqual((self.project / "demo.txt").read_bytes(), b"original")

    def test_local_only(self):
        result = self.cli("--topic", "one", "--check")
        self.assertEqual(result["status"], "local-check-only")
        for path in ("../private", ".env", "private.key", "auth.json", "C:/file"):
            with self.assertRaises(ValueError):
                self.cli("--write", path, "--check")
        with self.assertRaises(ValueError):
            self.cli("--budget", "32769", "--topic", "one")
        with self.assertRaises(ValueError):
            self.cli("--remember", "rules", data="Bearer " + "x" * 16)
        self.assertEqual(self.cli("--status")["runs"], 0)
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
