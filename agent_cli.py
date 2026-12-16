"""syd console entry point. One compact JSON response per command."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import editor_core as core
import media_runtime as runtime
import project_service as service
from project_service import AgentError, require, local, relative
from auto_compose import compose, PRESETS
from project_operations import summary, timeline, apply

GUIDE = """Work in a dedicated folder containing all media. Use relative paths. Read one JSON line; ok=false gives code/action. No overwrites.
Make and verify: syd create --media photos --audio song.mp3 --preset cinematic --output trip.mp4
Editable draft only: syd create trip.json --images photos --audio song.mp3
Use --preset shorts for 9:16, --subtitles file.srt or .lrc, --title TEXT, --ending TEXT.
Review only if needed: syd preview trip.json --sheet 6
Inspect briefly: syd inspect trip.json. For IDs add --timeline --from 0 --to 10 --limit 5.
Edit in one call: syd apply trip.json --file changes.json (JSON array; see syd help apply).
Export: syd render trip.json --output final.mp4. For long work use --background then syd status ID.
Use syd help COMMAND only when needed. Avoid reading the full project, listing assets or polling every frame."""
COMMANDS = "skill help doctor presets scan create inspect validate edit apply preview render verify open status cancel history batch mcp".split()
TRANSITIONS = ("cut", "dissolve", "slide", "fade_black")


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise AgentError("ARGUMENTS", self.prog.replace("syd ", "help "), hint=message[:160])


def parser(command):
    p = Parser(prog="syd " + command, add_help=False, allow_abbrev=False)
    if command not in ("help", "skill"):
        p.add_argument("--quiet", action="store_true", help="return only essential outputs")
        p.add_argument("--verbose", action="store_true", help="include local timing")
    if command == "help":
        p.add_argument("topic", nargs="?", choices=COMMANDS)
    if command == "scan":
        p.add_argument("folder")
        p.add_argument("--detail", action="store_true")
    if command in ("inspect", "validate", "apply", "edit", "render", "preview", "open", "history"):
        p.add_argument("project")
    if command in ("status", "cancel"):
        p.add_argument("job")
    if command == "apply":
        source = p.add_mutually_exclusive_group(required=True)
        source.add_argument("--file")
        source.add_argument("--ops", help="inline JSON array")
    if command == "batch":
        p.add_argument("--file", required=True)
    if command in ("apply", "edit"):
        p.add_argument("--revision")
    if command in ("apply", "edit", "create", "render", "batch"):
        p.add_argument("--dry-run", action="store_true")
    if command in ("scan", "inspect"):
        p.add_argument("--summary", action="store_true", help="compact counts (default)")
    if command in ("scan", "inspect", "history"):
        p.add_argument("--limit", type=int, default=10)
        p.add_argument("--offset", type=int, default=0)
        p.add_argument("--fields")
    if command == "inspect":
        p.add_argument("--timeline", "--detail", action="store_true")
        p.add_argument("--from", dest="start", type=float, default=0)
        p.add_argument("--to", dest="end", type=float, default=float("inf"))
    if command == "create":
        p.add_argument("project", nargs="?")
        for key in ("media", "images", "audio"):
            p.add_argument("--"+key)
        p.add_argument("--preset", choices=PRESETS, default="music")
        p.add_argument("--fit", choices=["audio"])
        p.add_argument("--seconds", type=float, default=4, help="seconds per still without music")
        p.add_argument("--portrait", action="store_true")
    if command in ("create", "edit"):
        for key in ("title","ending","subtitles"):
            p.add_argument("--"+key)
        p.add_argument("--transition", choices=TRANSITIONS)
        p.add_argument("--transition-duration", type=float, default=.5)
        p.add_argument("--motion", choices=("none","gentle"))
    if command == "edit":
        p.add_argument("--gain", type=float)
    if command == "verify":
        p.add_argument("video")
    if command in ("create", "preview", "render"):
        p.add_argument("--output", "-o")
    if command in ("create", "render"):
        p.add_argument("--gpu", choices=("cpu","auto"), default="cpu")
        p.add_argument("--audio-mode", choices=("original","normalize","limit"), default="original")
        p.add_argument("--verify", action="store_true", help="always enabled")
    if command == "preview":
        p.add_argument("--sheet", type=int, default=6)
    if command == "render":
        p.add_argument("--background", action="store_true")
    return p


def help_for(topic):
    if not topic:
        return dict(commands=COMMANDS, start="syd skill")
    result = dict(usage=parser(topic).format_usage().strip())
    if topic == "apply":
        result.update(examples=[dict(op="title", text="Trip"), dict(op="ending", text="Thanks"),
                                dict(op="transition", type="dissolve", seconds=.6, target="images"),
                                dict(op="motion", type="gentle"), dict(op="volume", target="music", gain=.7),
                                {"op":"fade","in":1,"out":3}, dict(op="text", text="Hi", start=1, end=2),
                                dict(op="subtitles", file="lyrics.lrc")],
                      target="Use clip ID instead of images/music for a single clip.")
    if topic == "batch":
        result["example"] = [["create","--media","photos","-o","one.mp4"],["render","two.json","-o","two.mp4"]]
    return result


def launch_args():
    return [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, str(Path(__file__).resolve())]


def run(command, a, cancel, report=None):
    if command == "skill":
        return dict(guide=GUIDE)
    if command == "help":
        return help_for(a.topic)
    if command == "doctor":
        return dict(version=runtime.APP_VERSION, ffmpeg=bool(service.bundled_tool("ffmpeg")),
                    ffprobe=bool(service.bundled_tool("ffprobe")), gpu="probed_on_auto_render")
    if command == "presets":
        return dict(presets=list(PRESETS))
    if command == "scan":
        return service.scan(local(a.folder), cancel, a.detail, a.limit, a.offset)
    if command == "verify":
        return service.verify(local(a.video, {".mp4"}))
    if command in ("status", "cancel", "history", "batch"):
        import agent_jobs
        return agent_jobs.manage(command, a)
    if command == "create":
        require(a.project or a.output, "NAME_REQUIRED", "help create")
        output = local(a.output, {".mp4"}, output=True) if a.output else None
        path = local(a.project or output.with_suffix(".json"), {".json"}, output=True)
        project, paths = compose(a, cancel)
        info = summary(project)
        if a.dry_run:
            return dict(info, dry_run=True)
        rev = service.save(project, path)
        result = dict(project=relative(path), revision=rev, duration=info["duration"],
                      clips=info["images"]+info["videos"])
        if output:
            try:
                result.update(service.render(project, output, cancel, a.gpu, a.audio_mode, report, paths))
            except (core.EditorError, AgentError, OSError, subprocess.SubprocessError) as exc:
                raise AgentError("RENDER_FAILED", "render", project=relative(path),
                                 reason=error_result(exc)["code"]) from exc
        return result

    path = local(a.project, {".json"})
    rev = service.revision(path)
    project = service.load(path)
    if command == "inspect":
        if a.timeline:
            require(0 <= a.start < a.end)
            return dict(timeline(project, a.start, a.end, a.offset, a.limit), revision=rev)
        return dict(summary(project), revision=rev)
    if command == "validate":
        service.prepare(project, cancel)
        return dict(valid=True, revision=rev, **summary(project))
    if command == "preview":
        dest = local(a.output or path.with_suffix(".jpg"), {".jpg",".jpeg"}, output=True)
        return service.preview(project, dest, a.sheet, cancel)
    if command == "render":
        output = local(a.output or path.with_suffix(".mp4"), {".mp4"}, output=True)
        if a.dry_run:
            service.prepare(project, cancel)
            return dict(summary(project), dry_run=True, output=relative(output))
        if a.background:
            import agent_jobs
            return agent_jobs.launch(path, rev, output, a)
        return service.render(project, output, cancel, a.gpu, a.audio_mode, report)
    if command in ("apply", "edit"):
        require(not a.revision or a.revision == rev, "PROJECT_CHANGED", "inspect")
        if command == "apply":
            operations = json.loads(a.ops) if a.ops is not None else service.read_json(local(a.file, {".json"}))
        else:
            operations = [dict(op=k, text=getattr(a,k)) for k in ("title","ending") if getattr(a,k)]
            if a.transition:
                operations.append(dict(op="transition", type=a.transition, seconds=a.transition_duration))
            if a.motion:
                operations.append(dict(op="motion", type=a.motion))
            if a.gain is not None:
                operations.append(dict(op="volume", gain=a.gain))
            if a.subtitles:
                operations.append(dict(op="subtitles", file=a.subtitles))
        changed = apply(project, operations)
        if a.dry_run:
            return dict(dry_run=True, changed=changed, revision=rev)
        return dict(changed=changed, revision=service.save(project, path, rev))
    if command == "open":
        cmd = ([str(Path(sys.executable).with_name("Seonyuldam.exe"))] if getattr(sys, "frozen", False)
               else [sys.executable, str(Path(__file__).with_name("seonyuldam.py"))])
        process = subprocess.Popen(cmd + ["--project", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        threading.Thread(target=process.wait, daemon=True).start()
        return dict(opened=relative(path))
    raise AgentError("UNKNOWN_COMMAND", "help")


def error_result(exc):
    if isinstance(exc, AgentError):
        return exc.result
    if isinstance(exc, FileExistsError):
        return dict(ok=False, code="OUTPUT_EXISTS", action="choose_new_name")
    if isinstance(exc, core.EditorError):
        return dict(ok=False, code="MEDIA_ERROR", action="validate", hint=str(exc).splitlines()[0][:140])
    if isinstance(exc, (OSError, subprocess.SubprocessError)):
        return dict(ok=False, code="IO_ERROR", action="check_files_and_tools")
    if isinstance(exc, (ValueError, KeyError, IndexError, TypeError, OverflowError, RecursionError)):
        return dict(ok=False, code="INVALID_INPUT", action="check_input")
    runtime.log_failure("agent", exc)
    return dict(ok=False, code="INTERNAL_ERROR", action="doctor")


def execute(argv, cancel=None, report=None):
    try:
        require(isinstance(argv, list) and argv and all(isinstance(x,str) for x in argv))
        command = argv[0]
        require(command in COMMANDS and command != "mcp", "UNKNOWN_COMMAND", "help")
        if "--help" in argv:
            return dict(ok=True, **help_for(command))
        a = parser(command).parse_args(argv[1:])
        if hasattr(a, "limit"):
            require(1 <= a.limit <= 50 and a.offset >= 0, "BAD_RANGE", "use_limit_1_to_50")
        start = time.monotonic()
        result = run(command, a, cancel or threading.Event(), report)
        if command in ("create","edit","apply","render") and not a.dry_run and "job" not in result:
            import agent_jobs
            try:
                project = result.get("project") or relative(local(a.project, {".json"}))
                agent_jobs.log(project, command, result.get("revision") or service.revision(Path(project)))
            except (AgentError, OSError):
                result["warning"] = "HISTORY_UNAVAILABLE"
        if getattr(a, "fields", None):
            keys = a.fields.split(",")
            require(all(k in result for k in keys), "UNKNOWN_FIELD", "inspect")
            result = {k:result[k] for k in keys}
        if getattr(a, "quiet", False) and command in ("create","render","preview","edit","apply"):
            result = {k:v for k,v in result.items() if k in
                      ("project","output","preview","verified","revision","job","state","dry_run","warning")}
        if getattr(a, "verbose", False):
            result["elapsed_ms"] = round(1000 * (time.monotonic() - start))
        return {"ok": True, **result}
    except Exception as exc:
        return error_result(exc)


def main():
    for stream in (sys.stdin, sys.stdout):
        if stream:
            stream.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if args == ["mcp"]:
        from agent_mcp import serve
        return serve()
    if len(args) == 2 and args[0] == "_worker":
        from agent_jobs import worker
        return worker(args[1])
    try:
        result = execute(["help"] if args in ([], ["--help"], ["-h"]) else args)
    except KeyboardInterrupt:
        result = dict(ok=False, code="CANCELLED", action="retry")
    print(compact(result), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
