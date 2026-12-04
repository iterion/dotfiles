#!/usr/bin/env python3
"""Local task routing, shared Jujutsu workspaces, and Rex task tabs."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from uuid import uuid4


class WorkError(Exception):
    pass


def run(argv, *, timeout=45):
    try:
        result = subprocess.run(
            [str(arg) for arg in argv], capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as error:
        raise WorkError(f"Command timed out: {argv[0]}. Inspect task state before retrying.") from error
    except OSError as error:
        raise WorkError(f"Could not run {argv[0]}: {error}") from error
    if result.returncode:
        raise WorkError(result.stderr.strip() or result.stdout.strip() or f"{argv[0]} failed")
    return result.stdout


def program(config, name):
    configured = config.get("commands", {}).get(name)
    if configured:
        found = shutil.which(configured)
    else:
        found = shutil.which(name)
    if found:
        return found
    if name == "rex" and not configured:
        candidates = [
            Path.home() / "Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex",
            Path("/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"),
        ]
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    raise WorkError(f"{name} is not installed or not on PATH")


def load_config(path):
    try:
        config = json.loads(path.read_text())
        for key in ["workspace_root", "state_dir", "router_home"]:
            config[key] = str(Path(config[key]).expanduser().resolve())
        ratio = config.get("worker_ratio", 65)
        if not isinstance(ratio, int) or not 20 <= ratio <= 80:
            raise ValueError("worker_ratio must be between 20 and 80")
        return config
    except (OSError, KeyError, ValueError) as error:
        raise WorkError(f"Could not read {path}: {error}") from error


def repositories(config):
    repos = {}
    for root_name in config.get("repo_roots", []):
        root = Path(root_name).expanduser().resolve()
        if not root.is_dir():
            continue
        for path in sorted(root.iterdir()):
            if path.is_symlink() or not path.is_dir():
                continue
            if (path / ".jj").exists() or (path / ".git").exists():
                if path.name in repos:
                    raise WorkError(f"Duplicate repository name {path.name}; use distinct configured roots")
                repos[path.name] = str(path)
    for name, path in config.get("repos", {}).items():
        path = Path(path).expanduser().resolve()
        if (path / ".jj").exists() or (path / ".git").exists():
            repos[name] = str(path)
    return {
        name: {
            "name": name,
            "path": path,
            "vcs": "jj" if (Path(path) / ".jj").is_dir() else "git-only",
            "hint": config.get("repo_hints", {}).get(name, ""),
            "aliases": [alias for alias, target in config.get("aliases", {}).items() if target == name],
        }
        for name, path in sorted(repos.items())
    }


def select_repo(config, name):
    repos = repositories(config)
    name = name if name in repos else config.get("aliases", {}).get(name, name)
    if name not in repos:
        raise WorkError(f"Unknown repository {name!r}; inspect `work repos`")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise WorkError("Repository names must not contain slashes or shell syntax")
    if repos[name]["vcs"] != "jj":
        raise WorkError(f"{name} is not a Jujutsu repository; initialize it explicitly before routing work")
    return repos[name]


def split_task_id(task_id):
    parts = task_id.split("/")
    if len(parts) != 2 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", parts[0]):
        raise WorkError("Task IDs have the form REPO/task-name")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", parts[1]) or len(parts[1]) > 64:
        raise WorkError("Task names must be at most 64 lowercase letters/digits with single hyphens")
    return parts


def record_path(config, task_id):
    repo, name = split_task_id(task_id)
    root = Path(config["state_dir"]) / "tasks"
    path = root / repo / f"{name}.json"
    if not path.resolve().is_relative_to(root.resolve()):
        raise WorkError("Task state escapes its configured directory")
    return path


def save_record(config, record):
    path = record_path(config, record["id"])
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    record["updated_at"] = datetime.now(timezone.utc).isoformat()
    stream = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(record, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def task_workspace(config, task_id, repo_path):
    workspace = Path(config["workspace_root"]) / task_id
    source = Path(repo_path)
    if (workspace != workspace.resolve() or workspace.is_symlink()
            or workspace.is_relative_to(source) or source.is_relative_to(workspace)):
        raise WorkError("Task workspace is redirected or overlaps its source repository")
    return workspace


def read_record(config, task_id):
    try:
        record = json.loads(record_path(config, task_id).read_text())
    except (OSError, ValueError) as error:
        raise WorkError(f"Could not read task {task_id}: {error}") from error
    if record.get("id") != task_id:
        raise WorkError("Task record ID does not match its path")
    repo_name, task_name = split_task_id(task_id)
    repo = select_repo(config, repo_name)
    if (record["repo"] != repo_name or repo["name"] != repo_name
            or record["repo_path"] != repo["path"]
            or record["workspace"] != str(Path(config["workspace_root"]) / task_id)
            or record["workspace_name"] != f"work-{repo_name}-{task_name}"):
        raise WorkError("Repository or workspace settings changed; inspect the saved task")
    return record


@contextmanager
def task_lock(config):
    directory = Path(config["state_dir"])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "launch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise WorkError("Another work launcher or cleanup is running; wait for it to finish") from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def rex(config, *args, command=(), endpoint=None, json_output=True):
    argv = [program(config, "rex"), "--autostart=false"]
    if endpoint:
        argv.extend(["-S", endpoint])
    argv.extend(args)
    if json_output:
        argv.append("--json")
    if command:
        argv.extend(["--", *command])
    output = run(argv)
    if not json_output:
        return
    try:
        return json.loads(output)
    except ValueError as error:
        raise WorkError("Rex returned invalid JSON; inspect the saved task before retrying") from error


def local_rex_identity(config):
    identity = rex(config, "whoami")
    if not identity.get("endpoint", "").startswith("unix://"):
        raise WorkError("work uses the local Rex server only")
    return identity


def choose_session(config, requested=None):
    identity = local_rex_identity(config)
    sessions = rex(config, "ls").get("sessions", [])
    selected = requested or identity.get("session_id")
    if not selected and len(sessions) == 1:
        selected = sessions[0]["session_id"]
    if not selected:
        choices = ", ".join(f"{item.get('label', '')}: {item['session_id']}" for item in sessions)
        raise WorkError(f"Choose a Rex session with --session ID. Available sessions: {choices or 'none'}")
    if selected not in {item["session_id"] for item in sessions}:
        raise WorkError(f"Rex session {selected} does not exist; choose one with --session ID")
    return selected, identity["endpoint"]


def snapshot(config, session, *, endpoint=None):
    data = rex(config, "session", "inspect", session, endpoint=endpoint)
    windows = {window["window_id"]: window for window in data.get("windows", [])}
    blocks = {
        block["block_id"]: {**block, "window_id": window["window_id"]}
        for window in windows.values()
        for layer in window.get("layers", [])
        for block in layer.get("blocks", [])
    }
    return windows, blocks


def jj_store(workspace):
    marker = Path(workspace) / ".jj/repo"
    if marker.is_file():
        return (marker.parent / marker.read_text().strip()).resolve()
    if marker.is_dir():
        return marker.resolve()
    raise WorkError(f"{workspace} is not an available Jujutsu workspace")


def jj(config, directory, *args, snapshot=False):
    argv = [program(config, "jj"), "--color=never", "--no-pager", "-R", directory]
    if not snapshot:
        argv.append("--ignore-working-copy")
    return run([*argv, *args], timeout=180)


def json_lines(output):
    return [json.loads(line) for line in output.split("\n") if line]


def registration(config, record, *, directory=None):
    template = ('"[" ++ json(name) ++ "," ++ json(root) ++ "," ++ json(target.commit_id()) '
                '++ "," ++ json(target.current_working_copy()) ++ "]\\n"')
    rows = json_lines(jj(config, directory or record["repo_path"], "workspace", "list", "-T", template))
    if any(name != record["workspace_name"] and root == record["workspace"] for name, root, _, _ in rows):
        raise WorkError(f"A different Jujutsu workspace is registered at {record['workspace']}")
    return next(({"root": root, "commit": commit, "current": current}
                 for name, root, commit, current in rows if name == record["workspace_name"]), None)


def workspace_metadata(record, workspace):
    metadata = workspace / ".jj"
    marker = metadata / "repo"
    working_copy = metadata / "working_copy"
    if (not metadata.is_dir() or metadata.is_symlink() or not marker.is_file() or marker.is_symlink()
            or jj_store(workspace) != jj_store(record["repo_path"])
            or not working_copy.is_dir() or working_copy.is_symlink()):
        raise WorkError(f"Unexpected Jujutsu metadata in {workspace}. Inspect the checkout before retrying.")
    return working_copy


def is_partial_add(record, workspace, working_copy, registered):
    return (not registered and record.get("pending") == "workspace" and not record.get("workspace_created")
            and {path.name for path in workspace.iterdir()} == {".jj"}
            and {path.name for path in working_copy.parent.iterdir()} == {"repo", "working_copy"}
            and not any(working_copy.iterdir()))


def require_registered_workspace(config, record, workspace, working_copy):
    kind = working_copy / "type"
    if kind.is_symlink() or not kind.is_file():
        raise WorkError(f"Incomplete Jujutsu metadata in {workspace}. Inspect the checkout before retrying.")
    registered = registration(config, record, directory=workspace)
    if not registered or registered["root"] != str(workspace) or not registered["current"]:
        raise WorkError(f"Jujutsu does not identify {workspace} as the registered task checkout")


def ensure_workspace(config, record):
    workspace = task_workspace(config, record["id"], record["repo_path"])
    if workspace.exists():
        if not record.get("workspace_created") and record.get("pending") != "workspace":
            raise WorkError("An unrecorded workspace already occupies this task path")
        working_copy = workspace_metadata(record, workspace)
        if is_partial_add(record, workspace, working_copy, registration(config, record)):
            # A failed add can leave just the shared-store pointer and an empty
            # working_copy directory. Set aside that exact shape before retrying.
            with tempfile.TemporaryDirectory(prefix=".failed-add-", dir=workspace.parent) as directory:
                workspace.rename(Path(directory) / workspace.name)
        else:
            require_registered_workspace(config, record, workspace, working_copy)
    if not workspace.exists():
        if record.get("workspace_created"):
            raise WorkError("The recorded workspace is missing; refusing to recreate it over lost work")
        if registration(config, record):
            raise WorkError("That Jujutsu workspace name is already registered. Inspect `jj workspace list` before retrying.")
        record["pending"] = "workspace"
        save_record(config, record)
        workspace.parent.mkdir(parents=True, exist_ok=True)
        jj(
            config, record["repo_path"], "workspace", "add", "--name", record["workspace_name"],
            "--revision", record["base_revision"], "--sparse-patterns", "full", workspace,
        )
        require_registered_workspace(config, record, workspace, workspace_metadata(record, workspace))
    if record.get("pending") == "workspace":
        # Add leaves an empty, stale checkout. An earlier update may already
        # have materialized it, and update-stale can overwrite files in a stale
        # checkout. When files exist, check freshness without updating them.
        if any(path.name != ".jj" for path in workspace.iterdir()):
            try:
                jj(config, workspace, "log", "-r", "@", "--no-graph", "-T", "commit_id", snapshot=True)
            except WorkError as error:
                raise WorkError(f"Pending workspace {workspace} contains files and could not be verified. "
                                f"Back them up before updating the checkout.\n{error}") from error
        else:
            jj(config, workspace, "workspace", "update-stale", snapshot=True)
    record["workspace_created"] = True
    if record.get("pending") == "workspace":
        record["pending"] = None
    save_record(config, record)


def worker_command(config, record, *, resume=False, new_thread=False):
    trust = "projects=" + "{" + json.dumps(record["workspace"]) + '={trust_level="trusted"}}'
    argv = [program(config, "codex"), "--cd", record["workspace"], "-c", trust,
            "--add-dir", str(jj_store(record["repo_path"]))]
    if resume and not new_thread:
        return [*argv, "resume", "--last"]
    prompt = (
        f"Work on task {record['id']} in this Jujutsu workspace. Read the repository's "
        "AGENTS.md instructions and use jj for version control. The user has a shell "
        "in this same workspace for collaboration. Implement and verify the task; "
        "leave pushes and merges to the user unless explicitly requested. "
        "This is the implementation worker, not the routing agent.\n\n"
        f"Original user request:\n{record['task']}"
    )
    if record.get("handoff"):
        prompt += f"\n\nRouter handoff:\n{record['handoff']}"
    return [*argv, prompt]


def reconcile(config, record, windows, blocks, retry):
    pending = record.get("pending")
    if pending == "window":
        matches = [window for window in windows.values() if window.get("label") == record["tab_label"]]
        if len(matches) == 1:
            window = matches[0]
            candidates = [block for block in blocks.values() if block["window_id"] == window["window_id"]]
            if len(candidates) == 1:
                record.update(window_id=window["window_id"], shell_block_id=candidates[0]["block_id"], pending=None)
    elif pending in {"worker", "shell"}:
        matches = [block for block in blocks.values()
                   if block.get("label") == f"{pending}:{record['id']}"
                   and block["window_id"] == record.get("window_id")]
        if len(matches) == 1:
            record[f"{pending}_block_id"] = matches[0]["block_id"]
            if pending == "worker":
                record["worker_started"] = True
            record["pending"] = None
    if record.get("pending"):
        if not retry:
            raise WorkError("A pane creation has an uncertain outcome. Inspect Rex, then use `work resume TASK --retry` if nothing was created")
        record["pending"] = None
    save_record(config, record)


def open_task(config, record, args, *, resume=False):
    program(config, "codex")
    session, endpoint = choose_session(config, args.session or record.get("session_id"))
    if record.get("rex_endpoint") and endpoint != record["rex_endpoint"]:
        raise WorkError("The task belongs to a different Rex server")
    if record.get("session_id") and session != record["session_id"]:
        if record.get("pending") in {"window", "worker", "shell"}:
            raise WorkError("Reconcile the pending creation in its original session first")
        existing_sessions = {item["session_id"] for item in rex(config, "ls").get("sessions", [])}
        if record["session_id"] in existing_sessions:
            old_blocks = snapshot(config, record["session_id"])[1]
            if record.get("worker_block_id") in old_blocks:
                raise WorkError("The worker is still open in its original Rex session; resume there or close it first")
            if record.get("shell_block_id") in old_blocks:
                raise WorkError("The shell is still open in its original Rex session; resume there or close it first")
        record.update(window_id=None, shell_block_id=None, worker_block_id=None)
    record.update(session_id=session, rex_endpoint=endpoint)
    save_record(config, record)
    ensure_workspace(config, record)
    windows, blocks = snapshot(config, session)
    reconcile(config, record, windows, blocks, getattr(args, "retry", False))
    # Pane IDs survive manual tab moves. Follow those IDs rather than starting
    # another worker merely because the original tab was closed or renamed.
    worker = blocks.get(record.get("worker_block_id"))
    shell = blocks.get(record.get("shell_block_id"))
    if worker and shell and worker["window_id"] != shell["window_id"]:
        raise WorkError("The task panes were moved to different tabs; put them together before restoring the layout")
    if worker or shell:
        record["window_id"] = (worker or shell)["window_id"]
    had_worker = bool(record.get("worker_started") or record.get("worker_block_id"))
    if had_worker and record.get("worker_block_id") not in blocks and not resume:
        record["status"] = "worker-exited"
        save_record(config, record)
        return record
    if record.get("window_id") not in windows:
        record["pending"] = "window"
        save_record(config, record)
        result = rex(config, "window", "new", record["tab_label"], "-s", session,
                     "-c", record["workspace"], f"--focus={str(not args.background).lower()}")
        record.update(window_id=result["window_id"], shell_block_id=result["block_ids"][0],
                      worker_block_id=None, pending=None)
        save_record(config, record)
        windows, blocks = snapshot(config, session)
    if record.get("shell_block_id") not in blocks:
        anchor = record.get("worker_block_id")
        if anchor not in blocks:
            raise WorkError("The task tab has no known panes; inspect Rex before resuming")
        record["pending"] = "shell"
        save_record(config, record)
        result = rex(config, "split", "-s", session, "-b", anchor, "--split=right",
                     "--ratio", str(100 - config.get("worker_ratio", 65)), "-c", record["workspace"],
                     "--label", f"shell:{record['id']}", "--focus=false")
        record.update(shell_block_id=result["block_ids"][0], pending=None)
        save_record(config, record)
    if record.get("worker_block_id") not in blocks:
        record["pending"] = "worker"
        save_record(config, record)
        command = worker_command(config, record, resume=resume and had_worker,
                                 new_thread=getattr(args, "new_thread", False))
        result = rex(config, "split", "-s", session, "-b", record["shell_block_id"], "--split=left",
                     "--ratio", str(config.get("worker_ratio", 65)), "-c", record["workspace"],
                     "--label", f"worker:{record['id']}", f"--focus={str(not args.background).lower()}",
                     command=command)
        record.update(worker_block_id=result["block_ids"][0], worker_started=True, pending=None)
    record.update(status="running", last_error=None)
    save_record(config, record)
    return record


def text_input(value, filename):
    if filename:
        return Path(filename).read_text()
    return value or ""


def require_launchable(record):
    if record["status"] == "cleaned":
        raise WorkError("This task was cleaned up. Choose a new task name to launch again.")
    if record.get("cleanup_started"):
        raise WorkError(f"Cleanup has started. Finish it with `work cleanup {record['id']}`.")


def launch(config, args):
    repo = select_repo(config, args.repo)
    task_id = f"{repo['name']}/{args.name}"
    split_task_id(task_id)
    task = text_input(args.task, args.task_file)
    if not task.strip():
        raise WorkError("Supply a nonempty --task or --task-file")
    handoff = text_input(None, args.handoff_file)
    path = record_path(config, task_id)
    if path.exists():
        record = read_record(config, task_id)
        require_launchable(record)
        if record["task"] != task or record.get("handoff", "") != handoff:
            raise WorkError("This task name already has a different request; choose a new name or use work resume")
        if args.base and args.base != record["base_revision"]:
            raise WorkError("An existing task cannot be silently rebased by the launcher")
    else:
        workspace = Path(config["workspace_root"]) / task_id
        if workspace.exists() or workspace.is_symlink():
            raise WorkError("The requested workspace path already exists without a task record")
        workspace = task_workspace(config, task_id, repo["path"])
        record = {
            "id": task_id, "repo": repo["name"], "repo_path": repo["path"],
            "workspace": str(workspace), "workspace_name": f"work-{repo['name']}-{args.name}",
            "base_revision": args.base or config.get("base_revision", "trunk()"),
            "task": task, "handoff": handoff, "tab_label": f"work: {task_id}",
            "created_at": datetime.now(timezone.utc).isoformat(), "status": "starting",
            "pending": None,
        }
        save_record(config, record)
    try:
        return open_task(config, record, args)
    except (WorkError, OSError, ValueError, KeyError) as error:
        record.update(status="incomplete", last_error=str(error))
        save_record(config, record)
        raise WorkError(f"{error}\nTask saved as {task_id}; inspect it with `work show {task_id}`") from error


def resume_task(config, args):
    record = read_record(config, args.id)
    require_launchable(record)
    try:
        return open_task(config, record, args, resume=True)
    except (WorkError, OSError, ValueError, KeyError) as error:
        record.update(status="incomplete", last_error=str(error))
        save_record(config, record)
        raise WorkError(f"{error}\nTask saved as {record['id']}") from error


def checkout_inventory(workspace):
    """Record entry identity and detect edits, including after an interrupted removal."""
    entries = {}
    device = workspace.lstat().st_dev

    def scan(path):
        info = path.lstat()
        if info.st_dev != device or (stat.S_ISDIR(info.st_mode) and path.is_mount()):
            raise WorkError(f"Checkout contains a mount point at {path}")
        identity = [info.st_dev, info.st_ino, info.st_mode]
        if stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                scan(child)
        else:
            identity.extend([info.st_size, info.st_mtime_ns, info.st_ctime_ns])
        entries[path.relative_to(workspace).as_posix()] = identity

    scan(workspace)
    return entries


def inspect_checkout(config, record, workspace):
    registered = registration(config, record)
    if not workspace.exists():
        if registered:
            raise WorkError("The checkout is missing and still registered. Locate it before retrying cleanup.")
        return None, None
    working_copy = workspace_metadata(record, workspace)
    if is_partial_add(record, workspace, working_copy, registered):
        return None, checkout_inventory(workspace)

    if not record.get("workspace_created") and record.get("pending") != "workspace":
        raise WorkError(f"Unrecorded checkout at {workspace}. Inspect it before retrying cleanup.")
    metadata = {
        ".jj": stat.S_IFDIR,
        ".jj/repo": stat.S_IFREG,
        ".jj/working_copy": stat.S_IFDIR,
        ".jj/working_copy/type": stat.S_IFREG,
        ".jj/working_copy/checkout": stat.S_IFREG,
        ".jj/working_copy/tree_state": stat.S_IFREG,
    }
    for path, kind in metadata.items():
        try:
            actual = stat.S_IFMT((workspace / path).lstat().st_mode)
        except FileNotFoundError as error:
            raise WorkError(f"Incomplete Jujutsu metadata in {workspace}. Inspect the checkout before retrying.") from error
        if actual != kind:
            raise WorkError(f"Unexpected Jujutsu metadata at {workspace / path}")
    before = checkout_inventory(workspace)
    require_registered_workspace(config, record, workspace, working_copy)
    # Snapshot only the task checkout. Its current commit must be disposable.
    commit = jj(config, workspace, "log", "-r", "@", "--no-graph", "-T",
                "if(empty && parents.len() == 1 && !description && !conflict && !bookmarks && !tags, commit_id)",
                snapshot=True)
    if not commit:
        raise WorkError(f"The working-copy commit has changes, references, or merge parents. Save your work "
                        f"in {workspace} and leave an empty, undescribed working-copy commit before retrying.")
    files = json_lines(jj(config, workspace, "file", "list", "-r", commit, "-T",
                          '"[" ++ json(path) ++ "," ++ json(file_type) ++ "]\\n"'))
    entries = checkout_inventory(workspace)
    expected = {".": stat.S_IFDIR, **metadata}
    tracked_types = {"file": stat.S_IFREG, "symlink": stat.S_IFLNK, "git-submodule": stat.S_IFDIR}
    for path, kind in files:
        if kind not in tracked_types:
            raise WorkError(f"Inspect {workspace / path} before cleaning up this checkout.")
        # An uninitialized gitlink may be absent, along with directories used only by it.
        missing_submodule = kind == "git-submodule" and path not in entries
        if not missing_submodule:
            expected[path] = tracked_types[kind]
        for parent in Path(path).parents:
            parent_path = parent.as_posix()
            if not missing_submodule or parent_path in entries:
                expected.setdefault(parent_path, stat.S_IFDIR)
    for path, identity in entries.items():
        if stat.S_IFMT(identity[2]) != expected.get(path):
            raise WorkError(f"Extra or unexpected entry at {workspace / path}. Move anything you want to keep "
                            "out of the checkout before retrying.")
    if expected.keys() != entries.keys():
        raise WorkError(f"The checkout in {workspace} is incomplete. Check for stale or sparse files before retrying.")
    if any(before.get(path) != entries.get(path) for path in (before.keys() | entries.keys()) - metadata.keys()):
        raise WorkError(f"Files in {workspace} changed during cleanup. Stop any remaining writers and retry.")
    return commit, entries


def cleanup_panes(config, record):
    pending = record.get("pending")
    ids = {record.get("worker_block_id"), record.get("shell_block_id")} - {None}
    if not ids and pending not in {"window", "worker", "shell"}:
        return
    endpoint = record.get("rex_endpoint") or local_rex_identity(config)["endpoint"]
    if not endpoint.startswith("unix://"):
        raise WorkError("Cleanup requires a local Rex server")

    def locate():
        managed = {}
        for session in rex(config, "ls", endpoint=endpoint)["sessions"]:
            session_id = session["session_id"]
            windows, blocks = snapshot(config, session_id, endpoint=endpoint)
            if (pending == "window" and any(window.get("label") == record["tab_label"]
                                            for window in windows.values())
                    or pending in {"worker", "shell"} and any(
                        block.get("label") == f"{pending}:{record['id']}" and block_id not in ids
                        for block_id, block in blocks.items()
                    )):
                raise WorkError("A Rex creation has an uncertain outcome. Reconcile the launch with "
                                "`work resume` or close the verified task panes in Rex and retry cleanup.")
            managed.update({block_id: session_id for block_id in ids.intersection(blocks)})
        return managed

    managed = locate()
    record.update(cleanup_started=True, status="cleaning", last_error=None, rex_endpoint=endpoint)
    save_record(config, record)
    # Closing the last block also removes its window. Closing by block ID
    # protects unrelated panes even when a task shell has been moved.
    for block_id, session_id in managed.items():
        rex(config, "block", "close", "-s", session_id, block_id, endpoint=endpoint, json_output=False)
    if locate():
        raise WorkError("Some managed Rex panes are still open. Retry cleanup.")


def remove_checkout(config, record, workspace):
    plan = record["cleanup_checkout"]
    staged = Path(plan["staged_path"])
    if (staged.parent != workspace.parent or not staged.name.startswith(f".{workspace.name}.cleanup-")
            or staged.is_symlink() or staged.resolve() != staged):
        raise WorkError("The staged checkout path is unexpected. Inspect the task record before retrying.")
    registered = registration(config, record)
    if registered and (registered["commit"] != plan["commit"] or registered["root"] not in {None, str(workspace)}):
        raise WorkError("The Jujutsu workspace registration changed during cleanup. Inspect it before retrying.")
    if workspace.exists():
        if staged.exists() or checkout_inventory(workspace) != plan["entries"]:
            raise WorkError(f"The checkout at {workspace} changed during cleanup. Inspect it before retrying.")
        workspace.rename(staged)
    if staged.exists():
        remaining = checkout_inventory(staged)
        if (any(plan["entries"].get(path) != identity for path, identity in remaining.items())
                or (registered and remaining != plan["entries"])):
            raise WorkError(f"The staged checkout at {staged} changed during cleanup. Inspect it before retrying.")
        if registered:
            try:
                jj(config, record["repo_path"], "workspace", "forget", record["workspace_name"])
            except WorkError as error:
                raise WorkError(f"{error}\nCheckout staged at {staged}") from error
            if checkout_inventory(staged) != remaining:
                raise WorkError(f"The staged checkout at {staged} changed during cleanup. Inspect it before retrying.")
        shutil.rmtree(staged)
    elif registered:
        raise WorkError("The staged checkout is missing and still registered. Locate it before retrying.")


def cleanup_task(config, args):
    record = read_record(config, args.id)
    if record["status"] == "cleaned":
        return record
    try:
        workspace = task_workspace(config, record["id"], record["repo_path"])
        if not record.get("cleanup_checkout"):
            # Check before closing panes, and again after their processes stop.
            inspect_checkout(config, record, workspace)
            cleanup_panes(config, record)
            commit, entries = inspect_checkout(config, record, workspace)
            if entries is not None:
                record["cleanup_checkout"] = {
                    "commit": commit,
                    "entries": entries,
                    "staged_path": str(workspace.with_name(f".{workspace.name}.cleanup-{uuid4().hex}")),
                }
                record.update(cleanup_started=True, status="cleaning", last_error=None)
                save_record(config, record)
        if record.get("cleanup_checkout"):
            remove_checkout(config, record, workspace)
    except (WorkError, OSError, ValueError, KeyError) as error:
        record.update(status="cleanup-incomplete", last_error=str(error))
        save_record(config, record)
        raise WorkError(f"{error}\nCleanup saved for {record['id']}. See `work show {record['id']}`.") from error
    record.update(status="cleaned", pending=None, workspace_created=False, last_error=None,
                  window_id=None, shell_block_id=None, worker_block_id=None)
    record.pop("cleanup_checkout", None)
    record.pop("cleanup_started", None)
    save_record(config, record)
    return record


def infer_cleanup_task(config):
    root = Path(config["workspace_root"])
    cwd = Path.cwd()
    if cwd.is_relative_to(root):
        parts = cwd.relative_to(root).parts
        if len(parts) >= 2:
            task_id = "/".join(parts[:2])
            try:
                if record_path(config, task_id).is_file():
                    return task_id
            except WorkError:
                pass
    raise WorkError("The current directory is outside any recorded task workspace. Use `work cleanup REPO/TASK`.")


def detached_cleanup(args):
    # Neither the controlling terminal nor the task directory should anchor
    # cleanup. Files also keep output writable if the waiting process is killed.
    argv = [sys.executable, str(Path(__file__).resolve()), "--config", str(args.config.resolve()),
            "cleanup", args.id, "--detached"]
    if args.json:
        argv.append("--json")
    env = os.environ.copy()
    env.pop("REX_BLOCK", None)
    with tempfile.TemporaryFile(mode="w+t") as output, tempfile.TemporaryFile(mode="w+t") as errors:
        process = subprocess.Popen(argv, cwd="/", env=env, start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=errors)
        status = process.wait()
        output.seek(0)
        errors.seek(0)
        sys.stdout.write(output.read())
        sys.stderr.write(errors.read())
        return status


def list_tasks(config, live=False):
    directory = Path(config["state_dir"]) / "tasks"
    records = [json.loads(path.read_text()) for path in sorted(directory.glob("*/*.json"))]
    sessions = {}
    for record in records:
        if live and record.get("session_id") and record["status"] != "cleaned":
            session = record["session_id"]
            if session not in sessions:
                try:
                    sessions[session] = snapshot(config, session)[1]
                except WorkError as error:
                    sessions[session] = str(error)
            blocks = sessions[session]
            if isinstance(blocks, dict):
                record["worker_present"] = record.get("worker_block_id") in blocks
                record["shell_present"] = record.get("shell_block_id") in blocks
                if record.get("status") == "running" and not record["worker_present"]:
                    record["status"] = "worker-exited"
            else:
                record["live_error"] = blocks
        # Listing does not expose the original request or handoff text.
        records_keys = ["id", "repo", "workspace", "status", "session_id", "window_id",
                        "worker_block_id", "shell_block_id", "pending", "updated_at",
                        "worker_present", "shell_present", "live_error"]
        for key in list(record):
            if key not in records_keys:
                del record[key]
    return records


def start_router(config, task):
    directory = Path(config["router_home"])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not (directory / "AGENTS.md").is_file():
        raise WorkError("Router instructions are missing; apply the Home Manager configuration first")
    prompt = "Use $route-work as my work-routing agent. Stay available here for additional tasks."
    prompt += f"\n\nRoute this task:\n{task}" if task else " Wait for me to give you a task."
    argv = [program(config, "codex"), "--profile", "router", "--cd", str(directory), prompt]
    os.execv(argv[0], argv)


def parser():
    result = argparse.ArgumentParser(prog="work", description=__doc__)
    result.add_argument("--config", type=Path, default=Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "work-router/config.json")
    commands = result.add_subparsers(dest="command")
    router = commands.add_parser("route", help="Open the interactive routing agent")
    router.add_argument("task", nargs="?", default="")
    repos = commands.add_parser("repos", help="Discover local repositories")
    repos.add_argument("--json", action="store_true")
    launch_parser = commands.add_parser("launch", help="Launch a task workspace and two Rex panes")
    launch_parser.add_argument("repo")
    launch_parser.add_argument("--name", required=True)
    launch_parser.add_argument("--from", dest="base")
    inputs = launch_parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--task")
    inputs.add_argument("--task-file", type=Path)
    launch_parser.add_argument("--handoff-file", type=Path)
    resume = commands.add_parser("resume", help="Restore panes and resume the workspace's last Codex thread")
    resume.add_argument("id")
    resume.add_argument("--new-thread", action="store_true")
    resume.add_argument("--retry", action="store_true", help="Retry an uncertain creation after inspecting Rex")
    for item in [launch_parser, resume]:
        item.add_argument("--session", help="Explicit full Rex session ID")
        item.add_argument("--background", action="store_true", help="Preserve the current Rex focus")
        item.add_argument("--json", action="store_true")
    listing = commands.add_parser("list", help="List durable task records")
    listing.add_argument("--live", action="store_true", help="Also check whether the Rex panes still exist")
    listing.add_argument("--json", action="store_true")
    show = commands.add_parser("show", help="Show a task record, including its original request")
    show.add_argument("id")
    show.add_argument("--json", action="store_true")
    cleanup = commands.add_parser("cleanup", help="Close a task's Rex panes and remove its clean workspace")
    cleanup.add_argument("id", nargs="?", metavar="REPO/TASK", help="Defaults to the task in the current directory")
    cleanup.add_argument("--json", action="store_true")
    cleanup.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
    return result, commands.choices


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # A quoted natural-language request is shorthand for `work route REQUEST`.
    arguments, subcommands = parser()
    offset = 2 if argv[:1] == ["--config"] else (1 if argv and argv[0].startswith("--config=") else 0)
    if len(argv) > offset and not argv[offset].startswith("-") and argv[offset] not in subcommands:
        argv.insert(offset, "route")
    args = arguments.parse_args(argv)
    try:
        if args.command == "cleanup" and not args.detached:
            if args.id is None:
                args.id = infer_cleanup_task(load_config(args.config))
            return detached_cleanup(args)
        if args.command == "cleanup" and args.id is None:
            raise WorkError("The cleanup worker needs a task ID")
        config = load_config(args.config)
        if args.command in {None, "route"}:
            start_router(config, getattr(args, "task", ""))
        elif args.command == "repos":
            data = list(repositories(config).values())
            if args.json:
                print(json.dumps(data, indent=2))
            else:
                for repo in data:
                    print(f"{repo['name']:24} {repo['vcs']:8} {repo['path']}  {repo['hint']}")
        elif args.command in {"launch", "resume", "cleanup"}:
            action = {"launch": launch, "resume": resume_task, "cleanup": cleanup_task}[args.command]
            with task_lock(config):
                data = action(config, args)
            if args.json:
                print(json.dumps(data, indent=2))
            elif args.command == "cleanup":
                print(f"{data['id']}  {data['status']}")
            else:
                print(f"{data['id']}  {data['status']}\nWorkspace: {data['workspace']}\nRex tab: {data.get('window_id', 'not created')}")
        elif args.command == "list":
            data = list_tasks(config, args.live)
            if args.json:
                print(json.dumps(data, indent=2))
            else:
                for record in data:
                    live = f" worker={'open' if record['worker_present'] else 'closed'}" if "worker_present" in record else ""
                    print(f"{record['id']:40} {record['status']}{live}  {record['workspace']}")
        elif args.command == "show":
            data = read_record(config, args.id)
            if data.get("cleanup_checkout"):
                del data["cleanup_checkout"]["entries"]
            print(json.dumps(data, indent=2))
        return 0
    except (WorkError, OSError, ValueError) as error:
        print(f"work: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
