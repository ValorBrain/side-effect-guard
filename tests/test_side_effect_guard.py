"""Feeds hook events to side-effect-guard.py the way Claude Code does (JSON on stdin)
and checks the decision. Standard library only: python3 -m unittest -v tests/test_side_effect_guard.py
"""
import json, os, subprocess, sys, tempfile, time, unittest
from concurrent.futures import ThreadPoolExecutor

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "side-effect-guard.py")
SEND = "./send.sh reply --thread \"<CAF1abc@mail.example.com>\" --body \"Yes, Thursday 14:00 works.\""


class Guard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("SIDE_EFFECT") and k != "VALORBRAIN_API_KEY"}
        self.env["SIDE_EFFECT_DIR"] = self.dir
        self.env["SIDE_EFFECT_BASH"] = r"^\./send\.sh\b|\bgh\s+issue\s+comment\b"

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, event, session, tool="Bash", tin=None, env=None, **extra):
        tin = tin if tin is not None else {"command": SEND}
        ev = {"hook_event_name": event, "session_id": session, "tool_name": tool,
              "tool_input": tin, "cwd": self.dir, **extra}
        p = subprocess.run([sys.executable, "-I", SCRIPT], input=json.dumps(ev), text=True,
                           capture_output=True, env={**self.env, **(env or {})}, timeout=30)
        out = json.loads(p.stdout) if p.stdout.strip() else None
        return p.returncode, out, p.stderr

    def denied(self, out):
        return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"

    def reason(self, out):
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    # ---- one machine, the cases from the guide ----

    def test_first_call_allowed_second_denied_while_running(self):
        rc, out, _ = self.hook("PreToolUse", "A")
        self.assertEqual(rc, 0)
        self.assertIsNone(out)
        rc, out, _ = self.hook("PreToolUse", "B")
        self.assertTrue(self.denied(out))
        self.assertIn("has not finished it", self.reason(out))

    def test_done_call_denied_for_the_window(self):
        self.hook("PreToolUse", "A")
        self.hook("PostToolUse", "A", tool_response={"stdout": "queued"})
        _, out, _ = self.hook("PreToolUse", "C")
        self.assertTrue(self.denied(out))
        self.assertIn("already ran", self.reason(out))

    def test_done_call_allowed_after_the_window(self):
        env = {"SIDE_EFFECT_WINDOW": "1"}
        self.hook("PreToolUse", "A", env=env)
        self.hook("PostToolUse", "A", env=env)
        time.sleep(2.2)
        _, out, _ = self.hook("PreToolUse", "B", env=env)
        self.assertIsNone(out)

    def test_plain_failure_drops_the_claim(self):
        self.hook("PreToolUse", "A")
        self.hook("PostToolUseFailure", "A", error="smtp: 451 try again later\nexit code 1")
        _, out, _ = self.hook("PreToolUse", "B")
        self.assertIsNone(out)

    def test_timeout_keeps_the_claim_as_unknown(self):
        self.hook("PreToolUse", "A")
        self.hook("PostToolUseFailure", "A", error="Command timed out after 2m 0s")
        _, out, _ = self.hook("PreToolUse", "B")
        self.assertTrue(self.denied(out))
        self.assertIn("cut off", self.reason(out))
        self.assertIn(self.dir, self.reason(out))

    def test_interrupt_keeps_the_claim_as_unknown(self):
        self.hook("PreToolUse", "A")
        self.hook("PostToolUseFailure", "A", error="", is_interrupt=True)
        _, out, _ = self.hook("PreToolUse", "B")
        self.assertTrue(self.denied(out))
        self.assertIn("may have gone through", self.reason(out))

    def test_stuck_running_claim_goes_to_a_person(self):
        env = {"SIDE_EFFECT_PENDING": "1"}
        self.hook("PreToolUse", "A", env=env)
        time.sleep(1.5)
        _, out, _ = self.hook("PreToolUse", "B", env=env)
        self.assertTrue(self.denied(out))
        self.assertIn("never reported back", self.reason(out))

    def test_other_session_cannot_release_the_claim(self):
        self.hook("PreToolUse", "A")
        self.hook("PostToolUseFailure", "B", error="exit code 1")
        _, out, _ = self.hook("PreToolUse", "C")
        self.assertTrue(self.denied(out))

    def test_parallel_sessions_one_winner(self):
        with ThreadPoolExecutor(max_workers=20) as ex:
            results = list(ex.map(lambda i: self.hook("PreToolUse", "s%d" % i), range(20)))
        allowed = [r for r in results if r[1] is None and r[0] == 0]
        self.assertEqual(len(allowed), 1)

    def test_parallel_sessions_on_an_expired_claim_one_winner(self):
        env = {"SIDE_EFFECT_WINDOW": "1"}
        for rnd in range(5):
            self.hook("PreToolUse", "old%d" % rnd, env=env)
            self.hook("PostToolUse", "old%d" % rnd, env=env)
            time.sleep(1.2)
            with ThreadPoolExecutor(max_workers=12) as ex:
                results = list(ex.map(lambda i: self.hook("PreToolUse", "r%d-%d" % (rnd, i), env=env), range(12)))
            allowed = [r for r in results if r[1] is None and r[0] == 0]
            self.assertEqual(len(allowed), 1, "round %d" % rnd)
            winner = "r%d-%d" % (rnd, results.index(allowed[0]))
            self.hook("PostToolUseFailure", winner, env=env, error="exit code 1")

    # ---- what counts as a side effect ----

    def test_unguarded_command_passes_and_leaves_no_claim(self):
        _, out, _ = self.hook("PreToolUse", "A", tin={"command": "cat outbox.log"})
        self.assertIsNone(out)
        self.assertEqual(os.listdir(self.dir), [])

    def test_key_from_target_ignores_wording(self):
        env = {"SIDE_EFFECT_KEY_FROM": r"gh\s+issue\s+comment\s+(\d+)"}
        self.hook("PreToolUse", "A", tin={"command": "gh issue comment 77 --body 'Fixed in #80'"}, env=env)
        self.hook("PostToolUse", "A", tin={"command": "gh issue comment 77 --body 'Fixed in #80'"}, env=env)
        _, out, _ = self.hook("PreToolUse", "B",
                              tin={"command": "gh issue comment 77 --body 'This was fixed by #80, closing.'"}, env=env)
        self.assertTrue(self.denied(out))
        _, out, _ = self.hook("PreToolUse", "B", tin={"command": "gh issue comment 78 --body 'Fixed in #80'"}, env=env)
        self.assertIsNone(out)

    def test_default_patterns(self):
        env = dict(self.env)
        env.pop("SIDE_EFFECT_BASH")
        self.env = env
        guarded = [("Bash", {"command": "gh pr create --fill"}),
                   ("Bash", {"command": "gh api repos/o/r/issues/1/comments -f body=hi"}),
                   ("Bash", {"command": "curl -s -X POST https://api.example.com/send"}),
                   ("Bash", {"command": "curl -d @msg.json https://hooks.example.com/x"}),
                   ("mcp__slack__slack_send_message", {"channel": "C1", "text": "hi"}),
                   ("mcp__notion__notion-create-pages", {"title": "x"}),
                   ("mcp__github__push_files", {"repo": "x"})]
        passed = [("Bash", {"command": "git push origin main"}),
                  ("Bash", {"command": "curl -s https://api.example.com/status"}),
                  ("Bash", {"command": "grep -i post http://example.com/log"}),
                  ("mcp__github__get_issue_comments", {"n": 1}),
                  ("mcp__github__list_pull_request_comments", {"n": 1}),
                  ("mcp__x__get_posts", {"q": "x"})]
        for i, (tool, tin) in enumerate(guarded):
            self.hook("PreToolUse", "A%d" % i, tool=tool, tin=tin)
            _, out, _ = self.hook("PreToolUse", "B%d" % i, tool=tool, tin=tin)
            self.assertTrue(self.denied(out), (tool, tin))
        for i, (tool, tin) in enumerate(passed):
            self.hook("PreToolUse", "C%d" % i, tool=tool, tin=tin)
            _, out, _ = self.hook("PreToolUse", "D%d" % i, tool=tool, tin=tin)
            self.assertIsNone(out, (tool, tin))

    # ---- failing closed ----

    def test_unreachable_remote_denies(self):
        env = {"SIDE_EFFECT_GUARD_REMOTE": "valorbrain", "VALORBRAIN_API_KEY": "test",
               "VALORBRAIN_API_URL": "http://127.0.0.1:9"}
        _, out, _ = self.hook("PreToolUse", "A", env=env)
        self.assertTrue(self.denied(out))
        self.assertIn("Could not reach", self.reason(out))
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".json")], [])

    def test_unreachable_remote_fail_open(self):
        env = {"SIDE_EFFECT_GUARD_REMOTE": "valorbrain", "VALORBRAIN_API_KEY": "test",
               "VALORBRAIN_API_URL": "http://127.0.0.1:9", "SIDE_EFFECT_GUARD_FAIL_OPEN": "1"}
        rc, out, _ = self.hook("PreToolUse", "A", env=env)
        self.assertEqual(rc, 0)
        self.assertIsNone(out)

    def test_internal_error_exits_2(self):
        bad = os.path.join(self.dir, "file")
        open(bad, "w").close()
        rc, out, err = self.hook("PreToolUse", "A", env={"SIDE_EFFECT_DIR": os.path.join(bad, "sub")})
        self.assertEqual(rc, 2)
        self.assertIn("side-effect-guard error", err)


if __name__ == "__main__":
    unittest.main()
