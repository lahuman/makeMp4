"""Local, UI-independent project I/O and verified rendering for agents."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile

from PIL import Image

import editor_core as core
import video_media
from seonyuldam import bundled_tool
from disk_cache import FileLease


class AgentError(Exception):
    def __init__(self, code, action, **info):
        super().__init__(code)
        self.result = dict(ok=False, code=code, action=action, **info)


def require(condition, code="INVALID_INPUT", action="help", **info):
    if not condition:
        raise AgentError(code, action, **info)


def local(value, extensions=None, *, output=False):
    require(isinstance(value, (str, Path)) and str(value).strip(), "PATH_REQUIRED", "supply_local_path")
    name = str(value)
    require(not name.startswith(("\\", "//")) and "://" not in name and "\0" not in name
            and ":" not in name[2:] and not getattr(os.path, "isreserved", lambda _: False)(name),
            "INVALID_PATH", "use_local_file")
    raw = Path(value)
    path = raw.resolve()
    root = Path.cwd().resolve()
    require(path.is_relative_to(root) and ".syd" not in [s.lower() for s in path.relative_to(root).parts],
            "OUTSIDE_WORKSPACE", "run_from_common_parent")
    if extensions:
        require(path.suffix.lower() in extensions, "BAD_EXTENSION", "check_file_type")
    if output:
        require(not raw.is_symlink() and not path.exists(), "OUTPUT_EXISTS", "choose_new_name")
        require(path.parent.is_dir(), "FOLDER_MISSING", "create_parent_folder")
    else:
        require(path.is_file() if extensions else path.exists(), "MEDIA_MISSING", "check_path")
    return path


def relative(path):
    return Path(path).relative_to(Path.cwd().resolve()).as_posix()


def tool(name):
    result = bundled_tool(name)
    require(result, "TOOL_MISSING", "doctor", tool=name)
    return result


def store():
    folder = Path.cwd().resolve() / ".syd"
    require(folder.resolve() == folder, "INVALID_STORE", "check_workspace")
    folder.mkdir(exist_ok=True)
    return folder


def read_json(path):
    require(path.stat().st_size <= 32 * 1024**2, "INPUT_TOO_LARGE", "split_input")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def revision(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def load(path):
    raw = read_json(path)
    require(isinstance(raw, dict) and raw.get("version") == 3, "PROJECT_VERSION", "save_v3_in_gui")
    from project_validation import validate_shape
    validate_shape(raw)
    require(not raw.get("audio") and not raw.get("_migrated_v1"))
    for key, ext in (("assets", core.IMAGE_EXTS), ("audio_assets", core.AUDIO_EXTS),
                     ("video_assets", core.VIDEO_EXTS)):
        for item in raw.get(key, []):
            name = item["path"]
            require(not name.startswith(("\\", "//")) and "://" not in name, "INVALID_PATH", "use_local_file")
            local(path.parent / name, ext)
    for item in raw["texts"]:
        font = item.get("font", "malgun.ttf")
        require(isinstance(font, str) and Path(font).name == font and ":" not in font,
                "FONT_PATH", "use_system_font")
    project = core.load_project(path, data=raw)
    require(core.duration_samples(project) > 0, "EMPTY_TIMELINE", "add_media")
    return project


def save(project, path, expected=None):
    core.validate_project(project)
    if expected is not None:
        key = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
        lock_path = store() / (key + ".lock")
        require(not lock_path.is_symlink(), "INVALID_STORE", "check_workspace")
        lock = FileLease(lock_path)
        require(lock.acquire(), "PROJECT_BUSY", "retry")
        try:
            require(revision(path) == expected, "PROJECT_CHANGED", "inspect")
            core.save_project(project, path)
        finally:
            lock.close()
    else:
        # Stage in the same directory so relative media paths stay valid.
        temp = path.with_name("." + core.uid() + ".json")
        try:
            core.save_project(project, temp)
            publish(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return revision(path)


def publish(temp, path):
    if os.name == "nt":
        os.rename(temp, path)  # Windows rename fails if the destination exists.
    else:
        os.link(temp, path)


def files(folder, extensions):
    if folder.is_file():
        return [local(folder, extensions)]
    return sorted((local(p, extensions) for p in folder.iterdir()
                   if p.suffix.lower() in extensions and p.is_file() and not p.is_symlink()),
                  key=lambda p: ([int(s) if s.isdigit() else s.casefold()
                                   for s in re.split(r"(\d+)", p.name)], p.name))


def scan(folder, cancel, detail=False, limit=10, offset=0):
    result = dict(images=0, videos=0, audio=0, invalid=0, audio_duration=0, video_duration=0)
    entries = []
    paths = files(folder, core.IMAGE_EXTS | core.VIDEO_EXTS | core.AUDIO_EXTS)
    for i, path in enumerate(paths):
        ext = path.suffix.lower()
        try:
            if ext in core.IMAGE_EXTS:
                with Image.open(path) as image:
                    image.verify()
                result["images"] += 1
            elif ext in core.AUDIO_EXTS:
                result["audio_duration"] += core.probe_audio(path, tool("ffprobe"), cancel)
                result["audio"] += 1
            else:
                result["video_duration"] += video_media.probe_video(path, tool("ffprobe"), cancel)["duration"]
                result["videos"] += 1
        except (core.EditorError, OSError, ValueError, SyntaxError):
            result["invalid"] += 1
        if detail and offset <= i < offset + limit:
            entries.append(relative(path))
    if detail:
        result.update(files=entries, total=len(paths))
    for key in ("audio_duration", "video_duration"):
        result[key] = round(result[key], 3)
    return result


def prepare(project, cancel, *, audio=True):
    paths = {}
    if audio:
        for asset in project["audio_assets"]:
            path = asset["path"]
            duration = core.probe_audio(path, tool("ffprobe"), cancel)
            pcm, _, samples = core.analyze_audio_asset(path, tool("ffmpeg"), cancel, duration=duration)
            asset["samples"] = samples
            paths[asset["id"]] = pcm
    for asset in project["video_assets"]:
        info = video_media.prepare_video(asset["path"], tool("ffmpeg"), tool("ffprobe"), cancel)
        if info.get("pcm"):
            paths["video:" + asset["id"]] = info["pcm"]
        asset.update({k: v for k, v in info.items() if k not in ("pcm", "bins", "thumbnail", "proxy")})
    core.validate_project(project)
    return paths


def verify(path, expected=None):
    # A faststart index can still describe the whole movie after a partial copy.
    probe = subprocess.run([tool("ffprobe"), "-v", "error", "-count_packets", "-show_entries",
                            "format=duration:stream=codec_name,width,height,pix_fmt,nb_frames,nb_read_packets",
                            "-of", "json", str(path)], capture_output=True,
                           timeout=30 + path.stat().st_size / (10 * 1024**2))
    require(probe.returncode == 0 and not probe.stderr, "INVALID_MP4", "check_media")
    data = json.loads(probe.stdout)
    streams = data["streams"]
    video = next((s for s in streams if s.get("codec_name") == "h264"), {})
    duration = float(data["format"]["duration"])
    for stream in streams:
        if stream.get("codec_name") in ("h264", "aac"):
            count = stream.get("nb_read_packets")
            require(count and count == stream.get("nb_frames", count), "INVALID_MP4", "check_media")
    require(video.get("pix_fmt") == "yuv420p" and any(s.get("codec_name") == "aac" for s in streams)
            and math.isfinite(duration) and duration > 0, "INVALID_MP4", "check_streams")
    size = video["width"], video["height"]
    if expected:
        seconds = core.duration_seconds(expected)
        require(size == core.project_size(expected) and abs(duration - seconds) < .15
                and int(video["nb_read_packets"]) == core.total_frames(seconds),
                "VERIFY_FAILED", "check_timeline")
    return dict(verified=True, duration=round(duration, 3), resolution="%dx%d" % size)


def render(project, output, cancel, gpu="cpu", mode="original", report=None, paths=None):
    if paths is None:
        paths = prepare(project, cancel)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".syd-") as tmp:
        target = Path(tmp) / "render.mp4"
        core.export_video(project, core.duration_seconds(project), target, tool("ffmpeg"),
                          cancel, report, paths, acceleration=gpu, audio_mode=mode)
        result = verify(target, project)
        require(not cancel.is_set(), "CANCELLED", "retry")
        publish(target, output)
    return dict(result, output=relative(output), size_mb=round(output.stat().st_size / 1e6, 3))


def preview(project, output, count, cancel):
    require(1 <= count <= 16, "SHEET_SIZE", "use_1_to_16")
    prepare(project, cancel, audio=False)
    w, h = core.project_size(project)
    scale = 384 / max(w, h)
    w, h = round(w * scale), round(h * scale)
    cols = math.ceil(math.sqrt(count))
    image = Image.new("RGB", (w * cols, h * math.ceil(count / cols)), "#151820")
    frames = core.total_frames(core.duration_seconds(project))
    cache = core.LayerCache()
    with video_media.VideoFrameProvider(project["video_assets"], tool("ffmpeg"), cancel) as provider:
        for i in range(count):
            frame = round((frames-1) * i / max(count-1, 1))
            picture = core.render_scene(project, frame, video_frames=provider, cache=cache)
            image.paste(picture.resize((w, h), Image.Resampling.LANCZOS), (i % cols * w, i // cols * h))
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        temp = Path(tmp) / "sheet.jpg"
        image.save(temp, quality=88)
        publish(temp, output)
    return dict(preview=relative(output), frames=count)
