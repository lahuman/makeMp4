"""Deterministic v3 timelines. No Tk widgets or per-clip model calls."""
from PIL import Image

import editor_core as core
from project_service import local, files, prepare, require
from project_operations import apply, subtitles

# Transition, frames, final zoom percentage, music fade seconds.
PRESETS = {
    "music": ("dissolve", 15, 100, 1),
    "slideshow": ("dissolve", 20, 100, 1),
    "cinematic": ("dissolve", 36, 112, 3),
    "shorts": ("slide", 9, 108, .5),
    "travel": ("dissolve", 18, 110, 1),
    "lyrics": ("fade_black", 15, 100, 1),
    "podcast": ("cut", 0, 100, .5),
    "memorial": ("fade_black", 30, 105, 3),
    "presentation": ("cut", 0, 100, 0),
    "minimal": ("cut", 0, 100, 0),
}


def compose(args, cancel):
    project = core.fresh()
    transition, blend, zoom, fade = PRESETS[args.preset]
    if args.preset == "shorts" or args.portrait:
        core.set_project_size(project, (1080, 1920))
    size = core.project_size(project)
    if args.audio:
        path = local(args.audio, core.AUDIO_EXTS)
        project["audio_assets"].append(dict(id=core.uid(), path=str(path), samples=0))
    require(not (args.images and args.media), "AMBIGUOUS_MEDIA", "choose_images_or_media")
    visual = []
    if args.images or args.media:
        folder = local(args.images or args.media)
        for path in files(folder, core.IMAGE_EXTS if args.images else core.IMAGE_EXTS | core.VIDEO_EXTS):
            asset = dict(id=core.uid(), path=str(path))
            video = path.suffix.lower() in core.VIDEO_EXTS
            if not video:
                with Image.open(path) as im:
                    im.verify()
            project["video_assets" if video else "assets"].append(asset)
            visual.append((video, asset))
        require(visual, "NO_VISUAL_MEDIA", "scan")
    require(visual or args.audio, "NO_MEDIA", "scan")
    require(not args.fit or args.audio, "AUDIO_REQUIRED", "supply_audio")
    paths = prepare(project, cancel)
    if args.audio:
        audio = project["audio_assets"][0]
        clip = core.audio_defaults(audio["id"], 0, audio["samples"])
        fade_samples = min(round(fade * core.RATE), audio["samples"] // 2)
        clip.update(fade_in_samples=fade_samples, fade_out_samples=fade_samples)
        project["audio_clips"].append(clip)
        frames = core.total_frames(core.duration_seconds(project))
        require(len(visual) <= frames, "TOO_MANY_CLIPS", "use_longer_audio", frames=frames)
    elif not project["video_assets"]:
        project["settings"]["still_timeline"] = True
    require(0 < args.seconds <= 3600)
    start = 0
    for index, (video, asset) in enumerate(visual):
        if args.audio:
            end = (index + 1) * frames // len(visual)
        else:
            end = start + (asset["frames"] if video else max(1, round(args.seconds * core.FPS)))
        length = end - start
        if video:
            clip = core.video_defaults(asset["id"], start, min(asset["frames"], length), size)
            if length > asset["frames"]:
                clip.update(end=end, duration_frames=length)
            clip["audio_enabled"] = not args.audio and asset["has_audio"]
            project["videos"].append(clip)
        else:
            clip = core.image_defaults(asset["id"], start, end, size)
            clip["transition"].update(type=transition, frames=min(blend, length // 2))
            if zoom != 100:
                clip["motion"] = True
                clip["to"].update(zoom=zoom, x=round(size[0] * (.515 if index % 2 else .485)))
            project["images"].append(clip)
        clip["order"] = index
        start = end
    operations = [dict(op=k, text=getattr(args, k)) for k in ("title", "ending") if getattr(args, k)]
    if args.transition:
        operations.append(dict(op="transition", type=args.transition, seconds=args.transition_duration))
    if args.motion:
        operations.append(dict(op="motion", type=args.motion))
    if operations:
        apply(project, operations)
    if args.subtitles:
        subtitles(project, args.subtitles)
    core.validate_project(project)
    return project, paths
