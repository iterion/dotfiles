"""Exercise the CLI with real Jujutsu repositories and a stateful Rex stand-in."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zlib


CLI = Path(__file__).with_name("work.py")
FAKE_REX = r'''
import json, os, signal, sys
from pathlib import Path
path = Path(os.environ["WORK_TEST_REX_STATE"])
state = json.loads(path.read_text())
command = []
args = sys.argv[1:]
if "--" in args:
    index = args.index("--")
    args, command = args[:index], args[index+1:]
args = [arg for arg in args if arg not in ["--autostart=false", "--json"]]
if args[:1] == ["-S"]:
    args = args[2:]
state.setdefault("calls", []).append(args)
def save(): path.write_text(json.dumps(state))
def emit(value):
    save()
    print(json.dumps(value))
    sys.exit(0)
def value(flag, default=None):
    return args[args.index(flag)+1] if flag in args else default
def block(window, label, command=None):
    state["counter"] = state.get("counter", 0)+1
    result={"block_id": "block:"+str(state["counter"]), "label": label,
            "window_id": window["window_id"], "cwd": value("-c"), "command": command}
    window["layers"][0]["blocks"].append(result)
    return result
if args == ["whoami"]:
    identity={"endpoint": state.get("endpoint", "unix:///test/rex.sock")}
    if state.get("current_session"): identity["session_id"] = state["current_session"]
    emit(identity)
if args == ["ls"]: emit({"sessions": state["sessions"]})
if args[:2] == ["session", "inspect"]:
    if args[2] not in [session["session_id"] for session in state["sessions"]]:
        save(); print("session not found",file=sys.stderr); sys.exit(1)
    emit({"session_id": args[2], "windows": [window for window in state["windows"]
                                           if window.get("session_id", "session:test") == args[2]]})
if args[:2] == ["window", "new"]:
    state["counter"] = state.get("counter",0)+1
    window={"window_id": "window:"+str(state["counter"]), "label": args[2], "session_id": value("-s"),
            "layers": [{"blocks": []}]}
    state["windows"].append(window)
    shell=block(window,"shell")
    if state.pop("fail_after_window",False):
        save(); print("connection lost after window creation",file=sys.stderr); sys.exit(1)
    emit({"window_id":window["window_id"],"block_ids":[shell["block_id"]]})
if args[0] == "split":
    if state.pop("fail_before_worker",False):
        save(); print("connection lost before worker creation",file=sys.stderr); sys.exit(1)
    anchor=value("-b")
    window=next(window for window in state["windows"]
                if any(item["block_id"]==anchor for item in window["layers"][0]["blocks"]))
    created=block(window,value("--label"),command or None)
    if state.pop("fail_after_worker",False):
        save(); print("connection lost after worker creation",file=sys.stderr); sys.exit(1)
    emit({"window_id":window["window_id"],"block_ids":[created["block_id"]],"original_block_id":anchor})
if args[:2] == ["block", "close"]:
    session = value("-s")
    target = args[-1]
    for window in state["windows"]:
        if window.get("session_id", "session:test") != session:
            continue
        blocks = window["layers"][0]["blocks"]
        for pane in blocks:
            if pane["block_id"] != target:
                continue
            blocks.remove(pane)
            if not blocks:
                state["windows"].remove(window)
            if target == state.get("kill_caller_on_close"):
                state["checkout_present_when_caller_killed"] = Path(pane["cwd"]).is_dir()
                os.killpg(int(os.environ["WORK_TEST_CALLER"]), signal.SIGKILL)
            if state.pop("edit_on_close", False):
                (Path(pane["cwd"]) / "README.md").write_text("edited during pane shutdown\n")
            failed = state.pop("fail_after_close", False)
            save()
            if failed:
                print("connection lost after block close", file=sys.stderr)
            sys.exit(1 if failed else 0)
save(); print("unexpected Rex command: "+repr(args),file=sys.stderr); sys.exit(1)
'''


@unittest.skipUnless(shutil.which("jj"), "Jujutsu is required")
class WorkTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="work-router-test-", dir="/private/tmp" if Path("/private/tmp").exists() else None)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.repo = self.root / "repos/api"
        self.repo.parent.mkdir()
        self.jj("git", "init", str(self.repo))
        (self.repo / "README.md").write_text("base content\n")
        (self.repo / "AGENTS.md").write_text("Use jj.\n")
        self.jj("-R", str(self.repo), "new", "-m", "base")
        # Uncommitted work in the original checkout must not be snapshotted or copied.
        (self.repo / "README.md").write_text("dirty original checkout\n")
        self.source_commit = self.jj("-R", str(self.repo), "--ignore-working-copy", "log", "-r", "@", "--no-graph", "-T", "commit_id")
        self.rex_path = self.root / "rex"
        self.rex_path.write_text(f"#!{sys.executable}\n" + FAKE_REX)
        self.rex_path.chmod(0o755)
        self.state_path = self.root / "rex-state.json"
        self.state_path.write_text(json.dumps({
            "sessions": [{"session_id": "session:test", "label": "tests"}], "windows": [],
        }))
        self.config = {
            "repo_roots": [str(self.repo.parent)], "repos": {},
            "aliases": {"backend": "api"}, "workspace_root": str(self.root / "Work"),
            "state_dir": str(self.root / "state"), "router_home": str(self.root / "router"),
            "base_revision": "@-", "commands": {"rex": str(self.rex_path), "codex": sys.executable},
        }
        self.config_path = self.root / "config.json"
        self.config_path.write_text(json.dumps(self.config))
        self.env = {**os.environ, "WORK_TEST_REX_STATE": str(self.state_path)}
        self.request = "Fix login. Keep spaces, 'quotes', \"double quotes\", and\n$(touch NEVER_RUN); `echo literal`."
        self.workspace = self.root / "Work/api/fix-login"

    def jj(self, *args):
        result = subprocess.run(["jj", *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def cli(self, *args, ok=True, cwd=None):
        result = subprocess.run(self.argv(*args), capture_output=True, text=True, env=self.env, cwd=cwd, timeout=20)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def argv(self, *args):
        return [sys.executable, str(CLI), "--config", str(self.config_path), *args]

    def wrap_jj(self, body):
        real_jj = shutil.which("jj")
        wrapper = self.root / "jj"
        wrapper.write_text(f"#!{sys.executable}\nimport os, subprocess, sys\nfrom pathlib import Path\n"
                           f"args = sys.argv[1:]\nreal_jj = {real_jj!r}\n"
                           f"{body}\nos.execv(real_jj, [real_jj, *args])\n")
        wrapper.chmod(0o755)
        self.config["commands"]["jj"] = str(wrapper)
        self.config_path.write_text(json.dumps(self.config))

    def fail_add(self, *, after_registration=False):
        trigger = self.root / "fail-add"
        trigger.touch()
        if after_registration:
            action = "subprocess.run([real_jj, *args], check=True)"
        else:
            action = (
                'metadata = Path(args[-1]) / ".jj"\n'
                '    (metadata / "working_copy").mkdir(parents=True)\n'
                f'    (metadata / "repo").write_text({str(self.repo / ".jj/repo")!r})'
            )
        self.wrap_jj(f'''
if "add" in args and Path({str(trigger)!r}).is_file():
    Path({str(trigger)!r}).unlink()
    {action}
    sys.exit("simulated workspace add failure")
''')
        self.assertIn("simulated workspace add failure", self.launch(ok=False).stderr)
        self.assertEqual(self.task()["pending"], "workspace")

    def launch(self, *, ok=True):
        return self.cli("launch", "backend", "--name", "fix-login", "--task", self.request, "--json", ok=ok)

    def launch_with_submodule(self):
        git_dir = Path(self.jj("-R", str(self.repo), "git", "root"))

        def write_object(kind, contents):
            data = f"{kind} {len(contents)}\0".encode() + contents
            oid = hashlib.sha1(data).digest()
            name = oid.hex()
            path = git_dir / "objects" / name[:2] / name[2:]
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(zlib.compress(data))
            return oid

        # Seed a real gitlink for jj to import. No checkout of the submodule is needed.
        gitmodules = write_object("blob", b'[submodule "domains"]\n\tpath = vendor/domains\n\turl = ../domains\n')
        vendor = write_object("tree", b"160000 domains\0" + bytes.fromhex(self.source_commit))
        tree = write_object("tree", b"100644 .gitmodules\0" + gitmodules + b"40000 vendor\0" + vendor)
        signature = "Fixture <fixture@example.com> 1700000000 +0000"
        commit = write_object(
            "commit",
            f"tree {tree.hex()}\nauthor {signature}\ncommitter {signature}\n\nSubmodule fixture\n".encode(),
        )
        branch = git_dir / "refs/heads/submodule-fixture"
        branch.write_text(commit.hex() + "\n")
        self.jj("-R", str(self.repo), "--ignore-working-copy", "git", "import")
        self.config["base_revision"] = commit.hex()
        self.config_path.write_text(json.dumps(self.config))
        self.launch()
        return self.workspace / "vendor/domains"

    def rex_state(self):
        return json.loads(self.state_path.read_text())

    def change_rex(self, **values):
        state = self.rex_state()
        state.update(values)
        self.state_path.write_text(json.dumps(state))

    def task(self):
        return json.loads(self.cli("show", "api/fix-login", "--json").stdout)

    def test_workspace_is_isolated_and_request_is_passed_as_one_argument(self):
        record = json.loads(self.launch().stdout)
        workspace = Path(record["workspace"])
        self.assertEqual((workspace / "README.md").read_text(), "base content\n")
        self.assertEqual((self.repo / "README.md").read_text(), "dirty original checkout\n")
        # The source's working-copy commit stays dirty on disk, with no snapshot of its edit.
        self.assertEqual(self.source_commit, self.jj("-R", str(self.repo), "--ignore-working-copy", "log", "-r", "@", "--no-graph", "-T", "commit_id"))
        self.assertEqual(self.jj("-R", str(self.repo), "--ignore-working-copy", "file", "show", "-r", "@", "root:README.md"), "base content")
        self.assertEqual((workspace / "AGENTS.md").read_text(), "Use jj.\n")
        marker = workspace / ".jj/repo"
        self.assertEqual((marker.parent / marker.read_text().strip()).resolve(), self.repo / ".jj/repo")
        blocks = self.rex_state()["windows"][0]["layers"][0]["blocks"]
        self.assertEqual(len(blocks), 2)
        shell = next(item for item in blocks if item["command"] is None)
        worker = next(item for item in blocks if item["command"])
        self.assertEqual(shell["cwd"], str(workspace))
        self.assertEqual(worker["cwd"], str(workspace))
        self.assertIn(self.request, worker["command"][-1])
        self.assertNotIn("--profile", worker["command"])
        trust = worker["command"][worker["command"].index("-c")+1]
        self.assertIn(json.dumps(str(workspace)), trust)
        self.assertIn('trust_level="trusted"', trust)
        self.assertFalse((self.root / "NEVER_RUN").exists())
        self.assertEqual((self.root / "state/tasks/api/fix-login.json").stat().st_mode & 0o777, 0o600)

    def test_launch_is_idempotent_and_checks_request_identity(self):
        original = json.loads(self.launch().stdout)
        again = json.loads(self.launch().stdout)
        self.assertEqual(original["worker_block_id"], again["worker_block_id"])
        self.assertEqual(len(self.rex_state()["windows"]), 1)
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)
        result = self.cli("launch", "api", "--name", "fix-login", "--task", "a different request", ok=False)
        self.assertIn("different request", result.stderr)

    def test_router_entry_point_and_quoted_request(self):
        router_home = Path(self.config["router_home"])
        router_home.mkdir()
        (router_home / "AGENTS.md").write_text("Route work with the route-work skill.\n")
        capture = self.root / "codex-args.json"
        codex = self.root / "codex"
        codex.write_text(f"#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\nPath({str(capture)!r}).write_text(json.dumps(sys.argv[1:]))\n")
        codex.chmod(0o755)
        self.config["commands"]["codex"] = str(codex)
        self.config_path.write_text(json.dumps(self.config))
        self.cli(self.request)
        args = json.loads(capture.read_text())
        self.assertEqual(args[:4], ["--profile", "router", "--cd", str(router_home)])
        self.assertIn("$route-work", args[-1])
        self.assertIn(self.request, args[-1])
        self.assertEqual(self.rex_state()["windows"], [])
        self.cli()
        self.assertIn("Wait for me", json.loads(capture.read_text())[-1])

    def test_file_handoff_is_preserved_and_launch_lock_prevents_concurrent_start(self):
        request = self.root / "request.txt"
        handoff = self.root / "handoff.txt"
        request.write_text(self.request)
        handoff.write_text("Keep the agreed behavior.\nEvidence: a failing test.")
        result = self.cli("launch", "api", "--name", "from-file", "--task-file", str(request),
                          "--handoff-file", str(handoff), "--json")
        record = json.loads(result.stdout)
        self.assertEqual(record["task"], request.read_text())
        self.assertEqual(record["handoff"], handoff.read_text())
        with (self.root / "state/launch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.launch(ok=False)
            self.assertIn("Another work launcher", result.stderr)
            result = self.cli("cleanup", "api/fix-login", ok=False)
            self.assertIn("Another work launcher or cleanup", result.stderr)
        self.assertFalse((self.root / "Work/api/fix-login").exists())

    def test_recovers_window_created_before_response_was_lost(self):
        self.change_rex(fail_after_window=True)
        self.launch(ok=False)
        self.assertEqual(self.task()["pending"], "window")
        self.cli("resume", "api/fix-login", "--json")
        self.assertEqual(len(self.rex_state()["windows"]), 1)
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)

    def test_recovers_worker_created_before_response_was_lost(self):
        self.change_rex(fail_after_worker=True)
        self.launch(ok=False)
        self.cli("resume", "api/fix-login", "--json")
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)
        self.assertTrue(self.task()["worker_started"])

    def test_uncertain_creation_requires_an_explicit_retry(self):
        self.change_rex(fail_before_worker=True)
        self.launch(ok=False)
        result = self.cli("resume", "api/fix-login", "--json", ok=False)
        self.assertIn("uncertain outcome", result.stderr)
        self.cli("resume", "api/fix-login", "--retry", "--json")
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)

    def test_closed_tab_is_only_reopened_by_resume_and_resumes_codex(self):
        self.launch()
        self.change_rex(windows=[])
        result = json.loads(self.launch().stdout)
        self.assertEqual(result["status"], "worker-exited")
        self.assertEqual(self.rex_state()["windows"], [])
        self.cli("resume", "api/fix-login", "--json")
        blocks = self.rex_state()["windows"][0]["layers"][0]["blocks"]
        command = next(item["command"] for item in blocks if item["command"])
        self.assertEqual(command[-2:], ["resume", "--last"])
        self.assertEqual((Path(self.task()["workspace"]) / "README.md").read_text(), "base content\n")

    def test_new_thread_uses_original_task_without_recreating_workspace(self):
        self.launch()
        self.change_rex(windows=[])
        self.cli("resume", "api/fix-login", "--new-thread", "--json")
        command = next(item["command"] for item in self.rex_state()["windows"][0]["layers"][0]["blocks"] if item["command"])
        self.assertIn(self.request, command[-1])
        self.assertEqual(len(self.jj("-R", str(self.repo), "--ignore-working-copy", "workspace", "list").splitlines()), 2)

    def test_recreates_only_the_missing_shell_pane(self):
        self.launch()
        state = self.rex_state()
        state["windows"][0]["layers"][0]["blocks"] = [item for item in state["windows"][0]["layers"][0]["blocks"] if item["command"]]
        self.state_path.write_text(json.dumps(state))
        worker = self.task()["worker_block_id"]
        self.cli("resume", "api/fix-login", "--json")
        self.assertEqual(worker, self.task()["worker_block_id"])
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)

    def test_follows_existing_panes_when_their_tab_is_moved(self):
        self.launch()
        original = self.task()
        state = self.rex_state()
        state["windows"][0]["window_id"] = "window:moved"
        state["windows"][0]["label"] = "renamed by user"
        self.state_path.write_text(json.dumps(state))
        result = json.loads(self.cli("resume", "api/fix-login", "--json").stdout)
        self.assertEqual(result["window_id"], "window:moved")
        self.assertEqual(result["worker_block_id"], original["worker_block_id"])
        self.assertEqual(len(self.rex_state()["windows"]), 1)

    def test_does_not_duplicate_an_open_worker_in_another_session(self):
        self.launch()
        state = self.rex_state()
        state["sessions"].append({"session_id": "session:other"})
        self.state_path.write_text(json.dumps(state))
        result = self.cli("resume", "api/fix-login", "--session", "session:other", ok=False)
        self.assertIn("still open in its original", result.stderr)
        self.assertEqual(len(self.rex_state()["windows"]), 1)

    def test_listing_is_read_only_and_does_not_include_prompt_contents(self):
        self.launch()
        record_file = self.root / "state/tasks/api/fix-login.json"
        before = record_file.read_bytes()
        result = json.loads(self.cli("list", "--live", "--json").stdout)
        self.assertTrue(result[0]["worker_present"])
        self.assertTrue(result[0]["shell_present"])
        self.assertNotIn("task", result[0])
        self.assertEqual(before, record_file.read_bytes())

    def test_rejects_ambiguous_sessions_and_remote_server_without_workspace_creation(self):
        self.change_rex(sessions=[{"session_id":"session:a"},{"session_id":"session:b"}])
        self.assertIn("Choose a Rex session", self.launch(ok=False).stderr)
        self.assertFalse((self.root / "Work/api/fix-login").exists())
        self.change_rex(endpoint="https://another-host.example")
        self.assertIn("local Rex server", self.launch(ok=False).stderr)

    def test_rejects_existing_or_escaped_workspace_and_non_jj_repository(self):
        (self.root / "Work/api").mkdir(parents=True)
        (self.root / "Work/api/fix-login").symlink_to(self.repo, target_is_directory=True)
        self.assertIn("already exists", self.launch(ok=False).stderr)
        result = self.cli("launch", "api", "--name", "../../escape", "--task", "x", ok=False)
        self.assertIn("Task IDs", result.stderr)
        git_only = self.repo.parent / "git-only"
        (git_only / ".git").mkdir(parents=True)
        result = self.cli("launch", "git-only", "--name", "test", "--task", "x", ok=False)
        self.assertIn("not a Jujutsu", result.stderr)

    def test_missing_workspace_is_not_silently_recreated(self):
        self.launch()
        shutil.rmtree(self.root / "Work/api/fix-login")
        result = self.cli("resume", "api/fix-login", ok=False)
        self.assertIn("recorded workspace is missing", result.stderr)

    def test_resume_recovers_an_unregistered_partial_workspace_add(self):
        self.fail_add()
        working_copy = self.workspace / ".jj/working_copy"
        self.assertEqual(list(working_copy.iterdir()), [])
        self.cli("resume", "api/fix-login", "--json")
        self.assertEqual((self.workspace / "README.md").read_text(), "base content\n")
        self.assertEqual(self.task()["status"], "running")
        self.assertEqual(list(self.workspace.parent.iterdir()), [self.workspace])

    def test_resume_materializes_a_registered_checkout_after_add_response_is_lost(self):
        self.fail_add(after_registration=True)
        self.assertFalse((self.workspace / "README.md").exists())
        self.cli("resume", "api/fix-login")
        self.assertEqual((self.workspace / "README.md").read_text(), "base content\n")

    def test_resume_refuses_to_overwrite_files_in_a_stale_pending_checkout(self):
        self.fail_add(after_registration=True)
        valuable = self.workspace / "README.md"
        valuable.write_text("keep my changes")
        self.assertIn("Back them up", self.cli("resume", "api/fix-login", ok=False).stderr)
        self.assertEqual(valuable.read_text(), "keep my changes")
        self.assertEqual(self.task()["pending"], "workspace")
        self.assertEqual(self.rex_state()["windows"], [])

    def test_resume_preserves_edits_when_a_pending_checkout_was_already_materialized(self):
        self.fail_add(after_registration=True)
        self.jj("-R", str(self.workspace), "workspace", "update-stale")
        valuable = self.workspace / "README.md"
        valuable.write_text("keep my changes")
        self.cli("resume", "api/fix-login")
        self.assertEqual(valuable.read_text(), "keep my changes")
        self.assertEqual(self.task()["status"], "running")

    def test_resume_and_cleanup_preserve_unexpected_files_in_a_partial_add(self):
        self.fail_add()
        valuable = self.workspace / "notes"
        valuable.write_text("keep")
        for command in ["resume", "cleanup"]:
            self.assertIn("Incomplete Jujutsu metadata", self.cli(command, "api/fix-login", ok=False).stderr)
        self.assertEqual(valuable.read_text(), "keep")

    def test_resume_and_cleanup_preserve_partial_checkout_with_conflicting_registration(self):
        self.fail_add()
        other_checkout = self.root / "other"
        self.jj("-R", str(self.repo), "--ignore-working-copy", "workspace", "add",
                "--name", self.task()["workspace_name"], "--sparse-patterns", "full", str(other_checkout))
        self.jj("-R", str(other_checkout), "workspace", "update-stale")
        self.cli("resume", "api/fix-login", ok=False)
        self.cli("cleanup", "api/fix-login", ok=False)
        self.assertTrue((self.workspace / ".jj/working_copy").is_dir())
        self.assertTrue((other_checkout / "README.md").is_file())
        self.assertIn(self.task()["workspace_name"],
                      self.jj("-R", str(self.repo), "--ignore-working-copy", "workspace", "list"))

    def test_resume_and_cleanup_refuse_another_workspace_registered_at_the_task_path(self):
        self.fail_add()
        partial = self.workspace.with_name("partial")
        self.workspace.rename(partial)
        self.jj("-R", str(self.repo), "--ignore-working-copy", "workspace", "add",
                "--name", "someone-elses-workspace", "--sparse-patterns", "full", str(self.workspace))
        self.workspace.rename(self.workspace.with_name("other"))
        partial.rename(self.workspace)
        for command in ["resume", "cleanup"]:
            self.assertIn("different Jujutsu workspace", self.cli(command, "api/fix-login", ok=False).stderr)
        self.assertTrue((self.workspace / ".jj/working_copy").is_dir())

    def test_cleanup_can_remove_an_unregistered_partial_add(self):
        self.fail_add()
        self.cli("cleanup", "api/fix-login")
        self.assertFalse(self.workspace.exists())
        self.assertEqual(self.task()["status"], "cleaned")

    def test_cleanup_finishes_after_rex_kills_the_calling_pane(self):
        self.launch()
        self.change_rex(kill_caller_on_close=self.task()["shell_block_id"])
        # Give the caller its own process group, as Rex would. The fake Rex
        # server kills that group before acknowledging the pane close.
        caller = subprocess.run([
            sys.executable, "-c",
            'import os,sys; os.environ["WORK_TEST_CALLER"] = str(os.getpid()); os.execv(sys.argv[1], sys.argv[1:])',
            *self.argv("cleanup"),
        ], cwd=self.workspace, env=self.env, start_new_session=True, capture_output=True, timeout=20)
        self.assertEqual(caller.returncode, -signal.SIGKILL)
        record_file = self.root / "state/tasks/api/fix-login.json"
        deadline = time.monotonic() + 10
        while json.loads(record_file.read_text())["status"] == "cleaning" and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(self.rex_state()["checkout_present_when_caller_killed"])
        self.assertEqual(self.rex_state()["windows"], [])
        self.assertFalse(self.workspace.exists())
        self.assertNotIn(self.task()["workspace_name"],
                         self.jj("-R", str(self.repo), "--ignore-working-copy", "workspace", "list"))
        self.assertEqual((self.repo / "README.md").read_text(), "dirty original checkout\n")
        self.assertEqual(self.source_commit, self.jj("-R", str(self.repo), "--ignore-working-copy",
                                                     "log", "-r", "@", "--no-graph", "-T", "commit_id"))
        self.assertEqual(self.task()["status"], "cleaned")
        self.assertEqual(self.task()["task"], self.request)
        self.assertEqual(json.loads(self.cli("cleanup", "api/fix-login", "--json").stdout), self.task())
        self.assertIn("cleaned up", self.cli("resume", "api/fix-login", ok=False).stderr)
        self.assertIn("cleaned up", self.launch(ok=False).stderr)

    def test_cleanup_infers_task_inside_a_workspace_subdirectory(self):
        self.launch()
        nested = self.workspace / "src" / "login"
        nested.mkdir(parents=True)
        (nested / "note.txt").write_text("Login task changes")
        self.jj("-R", str(self.workspace), "commit", "-m", "Add login note")
        record = json.loads(self.cli("cleanup", "--json", cwd=nested).stdout)
        self.assertEqual(record["id"], "api/fix-login")
        self.assertEqual(record["status"], "cleaned")
        self.assertFalse(self.workspace.exists())

    def test_cleanup_requires_an_explicit_task_outside_a_recorded_workspace(self):
        self.launch()
        other = self.workspace.with_name("unmanaged")
        other.mkdir()
        before = self.rex_state()
        for cwd in (self.repo, self.workspace.parent, other):
            with self.subTest(cwd=cwd):
                result = self.cli("cleanup", cwd=cwd, ok=False)
                self.assertIn("Use `work cleanup REPO/TASK`", result.stderr)
        self.assertEqual(self.rex_state(), before)
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(self.task()["status"], "running")

    def test_cleanup_preserves_shared_tabs_and_follows_panes_to_other_sessions(self):
        self.launch()
        state = self.rex_state()
        original = state["windows"].pop()
        state["sessions"].append({"session_id": "session:other"})
        panes = original["layers"][0]["blocks"]
        for index, pane in enumerate(panes):
            state["windows"].append({
                "window_id": f"window:shared-{index}", "label": "Shared",
                "session_id": state["sessions"][index]["session_id"],
                "layers": [{"blocks": [pane, {"block_id": f"block:unrelated-{index}"}]}],
            })
        self.state_path.write_text(json.dumps(state))
        self.cli("cleanup", "api/fix-login")
        remaining = self.rex_state()["windows"]
        self.assertEqual([window["layers"][0]["blocks"] for window in remaining],
                         [[{"block_id": "block:unrelated-0"}], [{"block_id": "block:unrelated-1"}]])

    def test_cleanup_preserves_dirty_working_copy_and_ignored_files(self):
        self.launch()
        tracked = self.workspace / "README.md"
        tracked.write_text("keep my edits")
        result = self.cli("cleanup", "api/fix-login", ok=False)
        self.assertIn("working-copy commit has changes", result.stderr)
        self.assertEqual(tracked.read_text(), "keep my edits")
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)
        self.jj("-R", str(self.workspace), "restore")
        (self.workspace / ".gitignore").write_text("local-secrets\n")
        self.jj("-R", str(self.workspace), "commit", "-m", "Ignore local secrets")
        ignored = self.workspace / "local-secrets"
        ignored.write_text("keep my secrets")
        result = self.cli("cleanup", "api/fix-login", ok=False)
        self.assertIn("Extra or unexpected entry", result.stderr)
        self.assertEqual(ignored.read_text(), "keep my secrets")
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)
        self.assertIn("cleanup-incomplete", self.task()["status"])
        self.cli("resume", "api/fix-login")

    def test_cleanup_removes_empty_submodule_placeholder(self):
        submodule = self.launch_with_submodule()
        submodule.mkdir(parents=True, exist_ok=True)
        self.assertEqual(list(submodule.iterdir()), [])
        workspace_name = self.task()["workspace_name"]
        self.cli("cleanup", "api/fix-login")
        self.assertEqual(self.task()["status"], "cleaned")
        self.assertEqual(self.rex_state()["windows"], [])
        self.assertFalse(self.workspace.exists())
        self.assertNotIn(workspace_name, self.jj("-R", str(self.repo), "--ignore-working-copy", "workspace", "list"))

    def test_cleanup_allows_missing_submodule_placeholder(self):
        submodule = self.launch_with_submodule()
        if submodule.exists():
            submodule.rmdir()
        if submodule.parent.exists():
            submodule.parent.rmdir()
        self.cli("cleanup", "api/fix-login")
        self.assertEqual(self.task()["status"], "cleaned")
        self.assertFalse(self.workspace.exists())

    def test_cleanup_preserves_populated_submodule_and_panes(self):
        submodule = self.launch_with_submodule()
        submodule.mkdir(parents=True, exist_ok=True)
        local_file = submodule / "local-data"
        local_file.write_text("keep this")
        rex_before = self.rex_state()
        result = self.cli("cleanup", "api/fix-login", ok=False)
        self.assertIn(f"Extra or unexpected entry at {local_file}", result.stderr)
        self.assertEqual(self.task()["status"], "cleanup-incomplete")
        self.assertEqual(self.rex_state(), rex_before)
        self.assertTrue((self.workspace / ".gitmodules").is_file())
        self.assertEqual(local_file.read_text(), "keep this")

    def test_cleanup_preserves_committed_changes_in_the_shared_repository(self):
        self.launch()
        (self.workspace / "README.md").write_text("finished edits\n")
        self.jj("-R", str(self.workspace), "commit", "-m", "Finish fixing login")
        revision = self.jj("-R", str(self.workspace), "log", "-r", "@-", "--no-graph", "-T", "commit_id")
        self.cli("cleanup", "api/fix-login")
        self.assertEqual(self.jj("-R", str(self.repo), "--ignore-working-copy",
                                 "file", "show", "-r", revision, "root:README.md"), "finished edits")
        self.assertIn(revision, self.jj("-R", str(self.repo), "--ignore-working-copy", "log", "-r",
                                        "visible_heads()", "--no-graph", "-T", 'commit_id ++ "\\n"'))

    def test_cleanup_rechecks_for_edits_after_pane_shutdown(self):
        self.launch()
        self.change_rex(edit_on_close=True)
        result = self.cli("cleanup", "api/fix-login", ok=False)
        self.assertIn("working-copy commit has changes", result.stderr)
        self.assertEqual(self.task()["status"], "cleanup-incomplete")
        self.assertEqual((self.workspace / "README.md").read_text(), "edited during pane shutdown\n")
        self.assertEqual(self.rex_state()["windows"], [])
        self.jj("-R", str(self.workspace), "commit", "-m", "Save shutdown edit")
        self.cli("cleanup", "api/fix-login")
        self.assertEqual(self.task()["status"], "cleaned")

    def test_cleanup_leaves_panes_with_uncertain_ownership_until_reconciled(self):
        self.change_rex(fail_after_window=True)
        self.launch(ok=False)
        result = self.cli("cleanup", "api/fix-login", ok=False)
        self.assertIn("uncertain outcome", result.stderr)
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(len(self.rex_state()["windows"]), 1)
        self.cli("resume", "api/fix-login")
        self.cli("cleanup", "api/fix-login")
        self.assertEqual(self.rex_state()["windows"], [])

    def test_cleanup_refuses_symlink_and_missing_registered_checkout(self):
        self.launch()
        moved = self.workspace.with_name("moved")
        self.workspace.rename(moved)
        self.workspace.symlink_to(self.repo, target_is_directory=True)
        self.assertIn("redirected", self.cli("cleanup", "api/fix-login", ok=False).stderr)
        self.workspace.unlink()
        self.assertIn("missing and still registered", self.cli("cleanup", "api/fix-login", ok=False).stderr)
        self.assertTrue((moved / "README.md").is_file())
        self.assertEqual(len(self.rex_state()["windows"][0]["layers"][0]["blocks"]), 2)

    def test_cleanup_retries_rex_close_after_a_lost_response(self):
        self.launch()
        self.change_rex(fail_after_close=True)
        self.assertIn("connection lost", self.cli("cleanup", "api/fix-login", ok=False).stderr)
        self.assertEqual(self.task()["status"], "cleanup-incomplete")
        self.assertTrue(self.workspace.is_dir())
        self.assertIn("Cleanup has started", self.cli("resume", "api/fix-login", ok=False).stderr)
        self.cli("cleanup", "api/fix-login")
        self.assertEqual(self.task()["status"], "cleaned")

    def test_cleanup_retries_staged_checkout_after_a_lost_forget_response(self):
        self.launch()
        trigger = self.root / "fail-forget"
        trigger.touch()
        self.wrap_jj(f'''
if "forget" in args and Path({str(trigger)!r}).is_file():
    Path({str(trigger)!r}).unlink()
    subprocess.run([real_jj, *args], check=True)
    sys.exit("simulated forget response failure")
''')
        self.assertIn("simulated forget response failure", self.cli("cleanup", "api/fix-login", ok=False).stderr)
        record = self.task()
        self.assertEqual(record["status"], "cleanup-incomplete")
        staged = Path(record["cleanup_checkout"]["staged_path"])
        # Simulate a partial deletion and a file added before the retry.
        (staged / "README.md").unlink()
        added = staged / "notes"
        added.write_text("keep")
        self.assertIn("changed during cleanup", self.cli("cleanup", "api/fix-login", ok=False).stderr)
        self.assertEqual(added.read_text(), "keep")
        added.unlink()
        self.cli("cleanup", "api/fix-login")
        self.assertFalse(staged.exists())
        self.assertEqual(self.task()["status"], "cleaned")


if __name__ == "__main__":
    unittest.main()
