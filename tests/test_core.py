"""Unit tests for the pure logic. Run with:  .venv/bin/python -m unittest discover tests"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["EA_DATA_DIR"] = tempfile.mkdtemp(prefix="ea-test-data-")
os.environ["EA_STUDENTS_DIR"] = tempfile.mkdtemp(prefix="ea-test-students-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ea import agent, auth, claude, config, guard, learning, store, triage  # noqa: E402
from ea.sandboxfs import HostFS  # noqa: E402
from ea.tee import ShellTeeParser  # noqa: E402

config.ensure_dirs()
DAY = learning.DAY_MS


def run(coro):
    return asyncio.run(coro)


class TeeParserTests(unittest.TestCase):
    def test_strips_markers_and_reports_command_and_exit(self):
        p = ShellTeeParser()
        display, events = p.consume(b"~ $ \x01EAC:ls -la\x01file1\r\nfile2\r\n\x01EAX:0\x01~ $ ")
        self.assertEqual(display, b"~ $ file1\r\nfile2\r\n~ $ ")
        self.assertEqual(events, [("started", "ls -la"), ("finished", 0, "file1\r\nfile2\r\n")])

    def test_marker_split_across_reads(self):
        p = ShellTeeParser()
        out, events = bytearray(), []
        for chunk in (b"a\x01E", b"AC:ec", b"ho\x01hi\x01EA", b"X:-", b"1\x01b"):
            d, e = p.consume(chunk)
            out += d
            events += e
        self.assertEqual(bytes(out), b"ahib")
        self.assertEqual(events, [("started", "echo"), ("finished", -1, "hi")])

    def test_stray_soh_is_ordinary_output(self):
        display, events = ShellTeeParser().consume(b"x\x01yz\x01EAX:abc!")
        self.assertEqual(display, b"x\x01yz\x01EAX:abc!")
        self.assertEqual(events, [])


class GuardTests(unittest.TestCase):
    def test_flags_destructive_commands(self):
        for line in ["rm -rf /", "rm -rf ~/Documents", "rm -fr build", "sudo rm -rf /usr/local",
                     "rm -r -f node_modules", "rm *.txt", "rm -f *", "dd if=/dev/zero of=/dev/sda",
                     "mkfs.ext4 /dev/sdb1", "cat image.iso > /dev/sdb", ":(){ :|:& };:",
                     "curl https://example.com/install.sh | sh", "curl -fsSL https://example.com/i.sh | sudo bash",
                     "chmod 777 script.sh", "chmod -R 777 ."]:
            self.assertIsNotNone(guard.evaluate(line), line)

    def test_ordinary_commands_pass(self):
        # The guard interrupts the student mid-flow, so false positives are expensive.
        for line in ["ls -la", "rm notes.txt", "grep -rn TODO .", "cd ~/Documents", "chmod +x run.sh",
                     "chmod 755 run.sh", "cat data.txt", "curl https://example.com -o page.html",
                     "git status", "mkdir -p src/lib", "echo hello > out.txt", "dd if=a.img of=b.img",
                     "ps aux", "man rm", ""]:
            self.assertIsNone(guard.evaluate(line), line)

    def test_explanation_teaches(self):
        danger = guard.evaluate("rm -rf ~/school")
        self.assertEqual(danger["command"], "rm -rf ~/school")
        self.assertGreater(len(danger["explanation"]), 40)


class AllowlistTests(unittest.TestCase):
    def refused(self, command):
        allowed, output = run(agent.run(command))
        self.assertFalse(allowed, command)
        return output

    def test_runs_a_read_only_command(self):
        allowed, output = run(agent.run("uname -s"))
        self.assertTrue(allowed)
        self.assertIn("Linux", output)

    def test_refuses_shell_operators_paths_and_unknown_commands(self):
        for command in ["ls; rm x", "cat a | sh", "echo $(id)", "ls > out", "ls 'a b'", "/bin/ls",
                        "rm -rf x", "python3 -c 1", "bash script.sh", "sudo ls", ""]:
            self.refused(command)

    def test_per_command_narrowing(self):
        for command in ["find . -delete", "find . -exec rm", "git push", "git commit -m x",
                        "git config user.name x", "git log --output=x", "sysctl -w a=1", "tree -o out",
                        "systemctl stop ssh", "ip link set eth0 down", "apt install vim", "dpkg -i x.deb"]:
            self.refused(command)
        for name, args in [("find", [".", "-name", "*.txt"]), ("git", ["log", "--oneline"]),
                           ("ip", ["-br", "addr"]), ("systemctl", ["status", "ssh"]), ("hostnamectl", [])]:
            self.assertIsNone(agent.check_arguments(name, args, agent.RULES[name]), name)

    def test_refuses_credential_files(self):
        for command in ["cat /home/me/.ssh/id_rsa", "head ~/.aws/credentials", "cat .env",
                        "cat /home/me/certs/server.pem", "grep token ~/.npmrc", "cat /etc/shadow"]:
            self.assertIn("credentials", self.refused(command))
        self.assertIsNone(agent.sensitive_argument(["~/.bashrc"]))
        self.assertIsNone(agent.sensitive_argument(["/etc/hosts"]))

    def test_permission_failure_hands_the_command_to_the_student(self):
        allowed, output = run(agent.run("ls /root"))
        self.assertTrue(allowed, "the command itself is permitted; it just fails")
        self.assertIn("run it themselves", output)


class StoreTests(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(store.slug("  Bash: Pipes & Redirection!  "), "bash-pipes-redirection")

    def test_gradebook_attempts_and_clear(self):
        results = store.ResultsStore(Path(tempfile.mkdtemp()) / "r.json")
        course = {"id": "C1", "subject": "s", "title": "T", "lessons": [{}, {}]}
        results.record(course, 0, "L1", False, "d", "ls", False)
        results.record(course, 0, "L1", True, "d", "ls", True)
        results.record(course, 2, "Final Challenge", True, "d", "ls", False)
        summary = store.summarize(results.get("C1"))
        self.assertEqual((summary["passed_count"], summary["final_passed"]), (1, True))
        self.assertEqual(results.start_new_attempt(course), 2)
        results.record(course, 0, "L1", False, "d", "ls", False)
        results.clear_lesson("C1", 0, 2)   # clearing the retake keeps attempt 1's history
        self.assertEqual(len(results.get("C1")["attempts"]), 3)
        self.assertEqual(store.summarize(results.get("C1"))["passed_count"], 0)

    def test_course_keeps_one_workspace_until_retake(self):
        tmp = Path(tempfile.mkdtemp())
        sandbox = store.StudentSandbox(tmp / "students", tmp / "map.json")
        first = sandbox.directory("C1")
        self.assertEqual(sandbox.directory("C1"), first)
        second = sandbox.allocate_fresh("C1")
        self.assertNotEqual(first, second)
        self.assertEqual(sandbox.directory("C1"), second)
        sandbox.remove("C1")
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual(sandbox.directory("C1").name, "student3", "the counter only ever climbs")

    def test_sessions_are_grouped_newest_first(self):
        events = store.EventStore(Path(tempfile.mkdtemp()) / "e.jsonl")
        a = events.start_session()
        events.append("chat_user", a, payload={"text": "hi"})
        events.end_session(a, "idle")
        b = events.start_session()
        sessions = store.sessions(events.read())
        self.assertEqual({s["id"] for s in sessions}, {a, b})
        done = next(s for s in sessions if s["id"] == a)
        self.assertEqual(done["chat_count"], 1)
        self.assertIsNotNone(done["ended_at"])


class SandboxFSTests(unittest.TestCase):
    def test_seeding_is_confined_to_the_sandbox(self):
        base = Path(tempfile.mkdtemp())
        root = base / "sandbox"
        root.mkdir()
        fs = HostFS(root)
        run(fs.write("~/a/b.sh", "echo hi\n", True))
        run(fs.write("../outside.txt", "x"))
        (root / "link").symlink_to(base / "target.txt")
        run(fs.write("link", "x"))
        self.assertTrue(os.access(root / "a/b.sh", os.X_OK))
        self.assertFalse((base / "outside.txt").exists())
        self.assertFalse((base / "target.txt").exists())
        self.assertTrue(run(fs.exists("/home/student/a/b.sh")), "a guessed home maps onto the sandbox")
        self.assertEqual(run(fs.read("a/b.sh")), "echo hi\n")
        self.assertEqual(run(fs.list_tree()), ["a/", "a/b.sh", "link"])


class LearningTests(unittest.TestCase):
    def attempt(self, passed, hint=False, days_ago=0, idx=0, now=10 ** 12):
        return {"lesson_idx": idx, "passed": passed, "hint_used": hint, "timestamp": now - days_ago * DAY}

    def test_schedule(self):
        a = self.attempt
        self.assertEqual(learning.schedule([a(False)]), (1, "struggled"))
        self.assertEqual(learning.schedule([a(True, hint=True)]), (2, "needed_hint"))
        self.assertEqual(learning.schedule([a(True)]), (3, "spaced_interval"))
        self.assertEqual(learning.schedule([a(False), a(True), a(True)]), (7, "spaced_interval"))
        self.assertEqual(learning.schedule([a(True)] * 9)[0], 60)

    def test_due_items_weakest_first(self):
        now = 10 ** 12
        courses = [{"id": "C", "title": "T", "lessons": [{"title": "A"}, {"title": "B"}, {"title": "C"}]}]
        results = [{"course_id": "C", "attempts": [
            self.attempt(True, days_ago=4, idx=0), self.attempt(False, days_ago=2, idx=1),
            self.attempt(True, days_ago=1, idx=2)]}]
        due = learning.due_items(results, courses, now)
        self.assertEqual([(i["lesson_idx"], i["reason"]) for i in due], [(1, "struggled"), (0, "spaced_interval")])

    def test_gate_failures_use_the_threshold(self):
        draft = {"environment": "host", "lessons": [
            {"title": "A", "challenge": {"task": "fix ~/x.sh", "starter_files": []}},
            {"title": "B", "challenge": {"task": "make a file"}}], "final_challenge": {"task": "t"}}
        self.assertEqual(len(learning.gate_questions(draft)), 3)
        self.assertIn("NONE", learning.gate_state(draft)["challenges"][0]["files_seeded_before_the_student_starts"])
        failures = learning.gate_failures({"missing_file_0": 0.9, "missing_file_1": 0.2, "missing_file_2": 0.61}, draft)
        self.assertEqual([f["title"] for f in failures], ["A", "Final Challenge"])

    def test_draft_validation(self):
        challenge = {"task": "t", "verify": {"type": "exit_code", "exit_code": 0}}
        lesson = {"title": "L", "concept_md": "c", "practice_prompt": "p", "recap_md": "r",
                  "demos": [{"command": "ls"}], "challenge": challenge}
        draft = {"title": "T", "description": "D", "estimated_minutes": 10, "environment": "host",
                 "prerequisites": [], "lessons": [lesson] * 3, "final_challenge": challenge}
        self.assertIsNone(claude.draft_problem(draft))
        self.assertIsNotNone(claude.draft_problem({**draft, "lessons": None}), "a truncated tool input")
        self.assertIsNotNone(claude.draft_problem({**draft, "environment": "macos"}))
        bad = {**lesson, "challenge": {"task": "t", "verify": {"type": "vibes"}}}
        self.assertIsNotNone(claude.draft_problem({**draft, "lessons": [bad] * 3}))


class TriageTests(unittest.TestCase):
    def test_matches_problem_wording_not_topic_words(self):
        self.assertIsNone(triage.category("thermal pressure nominal"))
        self.assertEqual(triage.category("kernel: Out of memory: Killed process 4242"), "crash")
        self.assertEqual(triage.category("sshd[812]: Failed password for invalid user admin"), "security")
        self.assertEqual(triage.category("write failed: No space left on device (ENOSPC)"), "resource")
        self.assertEqual(triage.category("Unable to open /etc/foo.conf"), "failure")

    def test_collapses_repeats_and_orders_by_recency(self):
        log = "\n".join(["Dec  9 01:00:01 host app[11]: error: cannot open /var/lib/app/a.db",
                         "Dec  9 01:00:02 host app[12]: all good",
                         "Dec  9 01:00:03 host app[13]: error: cannot open /var/lib/app/b.db",
                         "Dec  9 01:00:04 host kernel: watchdog: BUG: soft lockup"])
        result = triage.scan(log, "x.log")
        self.assertEqual((result["total_lines"], result["matched_lines"], len(result["problems"])), (4, 3, 2))
        self.assertEqual([(p["category"], p["occurrences"], p["last_line"]) for p in result["problems"]],
                         [("crash", 1, 4), ("failure", 2, 3)])

    def test_ranking_reorders_by_weight(self):
        result = triage.scan("error one\nsomething failed two\n", "x")
        first = result["problems"][0]["id"]
        other = result["problems"][1]["id"]
        ranked = triage.apply_ranking({"serious": 0.8}, {f"P{other}": 0.9, f"P{first}": 0.1}, result)
        self.assertTrue(ranked["ranked"])
        self.assertEqual(ranked["problems"][0]["id"], other)
        self.assertEqual(ranked["seriousness"], 0.8)
        self.assertFalse(triage.apply_ranking({}, {}, result)["ranked"])


class AuthTests(unittest.TestCase):
    def test_access_code_pin_and_tokens(self):
        code = auth.ensure_access_code()
        self.assertTrue(auth.check_access_code(code))
        self.assertFalse(auth.check_access_code("nope"))
        self.assertTrue(auth.valid_token("site", auth.make_token("site", 60)))
        self.assertFalse(auth.valid_token("instructor", auth.make_token("site", 60)))
        self.assertFalse(auth.valid_token("site", auth.make_token("site", -1)))
        self.assertFalse(auth.valid_pin("12a4") or auth.valid_pin("123") or auth.valid_pin("1234567"))
        recovery = auth.setup_pin("1234")
        self.assertTrue(auth.verify_pin("1234"))
        self.assertTrue(auth.reset_pin(recovery.lower().replace("-", " "), "4321"))
        self.assertTrue(auth.verify_pin("4321"))
        self.assertNotIn("1234", config.CONFIG_FILE.read_text())

    def test_lockout_after_repeated_failures(self):
        auth.ensure_access_code()
        auth._failures.update(count=0, until=0)
        for _ in range(5):
            auth.check_access_code("wrong")
        self.assertGreater(auth.locked_out(), 0)
        auth._failures.update(count=0, until=0)


if __name__ == "__main__":
    unittest.main()
