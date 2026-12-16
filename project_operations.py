"""Small, validated editing vocabulary shared by CLI and MCP."""
import math
import re

import editor_core as core
from project_service import local, require


def summary(p):
    return dict(duration=round(core.duration_seconds(p), 3), resolution="%dx%d" % core.project_size(p),
                images=len(p["images"]), videos=len(p["videos"]),
                audio=len(p["audio_clips"]), texts=len(p["texts"]))


def timeline(p, start, end, offset, limit):
    rows = []
    for kind, items in (("image", p["images"]), ("video", p["videos"]),
                        ("audio", p["audio_clips"]), ("text", p["texts"])):
        for item in items:
            if kind == "audio":
                a, b = core.audio_start(item) / core.RATE, core.audio_end(item) / core.RATE
            else:
                a, b = item["start"] / core.FPS, item["end"] / core.FPS
            if a < end and b > start:
                row = dict(id=item["id"], kind=kind, start=round(a, 3), end=round(b, 3))
                if kind == "text":
                    row["text"] = item["text"][:64]
                rows.append(row)
    rows.sort(key=lambda row: row["start"])
    return dict(total=len(rows), clips=rows[offset:offset+limit])


def caption(p, role, text, start, end):
    require(isinstance(text, str) and text.strip() and len(text) <= 2000 and 0 <= start < end,
            "INVALID_CAPTION", "check_text_and_times")
    w, h = core.project_size(p)
    title = role in ("title", "ending")
    item = dict(id=core.uid(), role=role, start=start, end=end, text=text, x=w//2,
                y=round(h*(.37 if title else .77)), width=round(w*.88), size=64 if title else 46,
                font="malgun.ttf", color="#ffffff", background="#000000", background_alpha=140,
                outline=2, align="center", order=len(p["texts"]))
    p["texts"].append(item)


def subtitles(p, source):
    path = local(source, {".srt", ".lrc"})
    require(path.stat().st_size <= 4_000_000, "SUBTITLES_TOO_LARGE", "split_input")
    body = path.read_text(encoding="utf-8-sig").strip()
    frames = core.total_frames(core.duration_seconds(p))
    cues = []
    if path.suffix.lower() == ".srt":
        def stamp(value):
            hh, mm, ss, ms = map(int, re.split(r"[:,.]", value))
            require(mm < 60 and ss < 60 and ms < 1000)
            return round((hh*3600+mm*60+ss+ms/1000)*core.FPS)
        for block in re.split(r"\n\s*\n", body):
            lines = block.splitlines()
            if lines and lines[0].isdigit():
                lines.pop(0)
            require(len(lines) >= 2 and "-->" in lines[0], "INVALID_SRT", "check_timestamps")
            a, b = (stamp(t.strip()) for t in lines[0].split("-->"))
            cues.append((a, b, "\n".join(lines[1:])))
    else:
        marks = []
        for line in body.splitlines():
            pattern = r"\[(\d+):([0-5]\d(?:\.\d{1,3})?)\]"
            for m, s in re.findall(pattern, line):
                marks.append((round((int(m)*60+float(s))*core.FPS), re.sub(pattern, "", line).strip()))
        marks.sort(key=lambda mark: mark[0])
        for i, (a, text) in enumerate(marks):
            if text:
                cues.append((a, marks[i+1][0] if i+1 < len(marks) else frames, text))
    require(cues, "NO_CAPTIONS", "check_timestamps")
    for a, b, text in cues:
        caption(p, "subtitle", text, a, min(b, frames))


def number(value, maximum):
    require(type(value) in (float, int) and math.isfinite(value) and 0 <= value <= maximum)
    return value


def apply(p, operations):
    require(isinstance(operations, list) and 0 < len(operations) <= 1000, "INVALID_OPS", "help apply")
    frames = core.total_frames(core.duration_seconds(p))
    changes = {}
    for index, op in enumerate(operations):
        require(isinstance(op, dict))
        kind = op.get("op")
        allowed = {"title": {"text"}, "ending": {"text"}, "text": {"text","start","end"},
                   "transition": {"target","type","seconds"}, "motion": {"target","type"},
                   "volume": {"target","gain"}, "fade": {"target","in","out"},
                   "subtitles": {"file"}}
        require(isinstance(kind, str) and kind in allowed and set(op) <= allowed[kind] | {"op"},
                "INVALID_OP", "help apply", index=index)
        count = 1
        if kind in ("title", "ending"):
            existing = next((t for t in p["texts"] if t.get("role") == kind), None)
            if existing:
                require(isinstance(op["text"], str) and 0 < len(op["text"].strip()) <= 2000)
                existing["text"] = op["text"]
            else:
                length = min(3*core.FPS, max(1, frames//2))
                start = 0 if kind == "title" else frames-length
                caption(p, kind, op["text"], start, start+length)
        elif kind == "text":
            caption(p, "caption", op["text"], round(number(op["start"], frames/core.FPS)*core.FPS),
                    round(number(op["end"], frames/core.FPS)*core.FPS))
        elif kind == "subtitles":
            previous = len(p["texts"])
            subtitles(p, op["file"])
            count = len(p["texts"]) - previous
        else:
            visual = kind in ("transition", "motion")
            group = "images" if visual else "music"
            target = op.get("target", group)
            items = [c for c in p["images" if visual else "audio_clips"] if target in (group, c["id"])]
            require(items, "TARGET_MISSING", "inspect --timeline", index=index)
            count = len(items)
            for clip in items:
                if kind == "transition":
                    require(op["type"] in ("cut","dissolve","fade_black","slide"))
                    clip["transition"] = dict(type=op["type"], frames=round(number(op.get("seconds", .5), 60)*core.FPS))
                elif kind == "motion":
                    require(op["type"] in ("none", "gentle"))
                    clip["motion"] = op["type"] == "gentle"
                    clip["to"] = dict(clip["from"], zoom=clip["from"]["zoom"] * 1.1)
                elif kind == "volume":
                    clip["gain"] = number(op["gain"], 2)
                elif kind == "fade":
                    require("in" in op or "out" in op)
                    for side in ("in","out"):
                        if side in op:
                            clip["fade_"+side+"_samples"] = round(number(op[side], 3600)*core.RATE)
        changes[kind] = changes.get(kind, 0) + count
    core.validate_project(p)
    return changes
