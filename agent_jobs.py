"""Local background renders, cancellation and compact per-workspace history."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid

import disk_cache
import media_runtime
import project_service as service
from project_service import local, relative, require, store


def record(job):
    require(isinstance(job, str) and re.fullmatch("[0-9a-f]{16}", job), "UNKNOWN_JOB", "history")
    path = store() / (job + ".json")
    require(not path.is_symlink(), "INVALID_STORE", "check_workspace")
    return path


def write(entry):
    path = record(entry["job"])
    temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf8") as stream:
            json.dump(entry, stream, ensure_ascii=False)
        # A Windows reader can briefly deny replacement of the status file.
        for delay in (.01, .02, .04, .08, .16, None):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if delay is None: raise
                time.sleep(delay)
    finally:
        temp.unlink(missing_ok=True)


def log(project, command, revision):
    write(dict(job=uuid.uuid4().hex[:16], project=project, command=command,
               revision=revision, state="done", created=time.time()))


def launch(path, rev, output, args):
    from agent_cli import launch_args
    job = uuid.uuid4().hex[:16]
    entry = dict(job=job, project=relative(path), output=relative(output), state="queued", progress=0,
                 command="render", revision=rev, created=time.time(), gpu=args.gpu, mode=args.audio_mode)
    write(entry)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = subprocess.Popen(launch_args() + ["_worker", job], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags, start_new_session=os.name != "nt")
        threading.Thread(target=process.wait, daemon=True).start()
    except OSError:
        write(dict(entry, state="failed", code="START_FAILED"))
        raise
    return dict(job=job, state="queued")


def worker(job):
    from agent_cli import error_result
    path = record(job)
    entry = service.read_json(path)
    require(entry["job"] == job and entry["state"] == "queued")
    cancel, done = threading.Event(), threading.Event()
    marker = path.with_suffix(".cancel")
    def watch():
        while not done.wait(.1):
            if marker.exists():
                cancel.set()
                return
    def progress(value):
        if value != entry["progress"]:
            entry.update(progress=value)
            try:
                write(entry)
            except OSError as error:
                media_runtime.log_failure("job_progress", error)
    lease = None
    try:
        project = local(entry["project"], {".json"})
        output = local(entry["output"], {".mp4"}, output=True)
        key = hashlib.sha256(os.path.normcase(str(output)).encode()).hexdigest()
        lock = store() / (key + ".lock")
        require(not lock.is_symlink())
        lease = disk_cache.FileLease(lock)
        require(lease.acquire(), "OUTPUT_BUSY", "status")
        data = service.load(project)
        require(service.revision(project) == entry["revision"], "PROJECT_CHANGED", "inspect")
        entry.update(state="rendering")
        write(entry)
        if marker.exists():
            cancel.set()
        threading.Thread(target=watch, daemon=True).start()
        require(not cancel.is_set(), "CANCELLED", "retry")
        result = service.render(data, output, cancel, entry["gpu"], entry["mode"], progress)
        entry.update(result, state="done", progress=100)
    except Exception as exc:
        error = error_result(exc)
        if cancel.is_set():
            entry.update(state="cancelled", code="CANCELLED")
        else:
            entry.update(state="failed", code=error["code"], action=error["action"])
            if "hint" in error:
                entry["hint"] = error["hint"]
    finally:
        done.set()
        if lease:
            lease.close()
        write(entry)
    return 0 if entry["state"] == "done" else 1


def manage(command, args):
    if command == "batch":
        from agent_cli import execute
        jobs = service.read_json(local(args.file, {".json"}))
        require(isinstance(jobs, list) and 0 < len(jobs) <= 100)
        for row in jobs:
            require(isinstance(row, list) and row and row[0] in ("create", "render", "edit", "apply")
                    and all(isinstance(x,str) for x in row) and "--background" not in row)
        errors = []
        for i, row in enumerate(jobs):
            result = execute(row + (["--dry-run"] if args.dry_run else []))
            if not result["ok"]:
                errors.append([i, result["code"]])
        return dict(ok=not errors, total=len(jobs), failed=len(errors), errors=errors[:10])
    if command == "history":
        name = relative(local(args.project, {".json"}))
        rows = []
        for path in store().glob("*.json"):
            if not re.fullmatch("[0-9a-f]{16}", path.stem) or path.is_symlink():
                continue
            item = service.read_json(path)
            if item.get("project") == name:
                rows.append(item)
        rows.sort(key=lambda x: x["created"], reverse=True)
        return dict(total=len(rows), jobs=[{k:r[k] for k in ("job","command","state","revision")}
                                          for r in rows[args.offset:args.offset+args.limit]])
    path = record(args.job)
    require(path.is_file(), "UNKNOWN_JOB", "history")
    entry = service.read_json(path)
    if command == "cancel" and entry["state"] in ("queued","rendering"):
        marker = path.with_suffix(".cancel")
        if not marker.exists():
            marker.open("x").close()
        return dict(job=args.job, state="cancelling")
    return {k:entry[k] for k in ("job","state","progress","code","action","hint","output","verified") if k in entry}
