"""End-to-end Agent contract tests against the real editor and local codecs."""
from contextlib import chdir
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

from PIL import Image

import agent_cli
import agent_jobs
import editor_core as core
from seonyuldam import bundled_tool

CLI = str(Path(agent_cli.__file__).resolve())


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(chdir(self.temp.name))
        self.photos = Path("사진")
        self.photos.mkdir()
        for name, color in (("10", "blue"), ("2", "red")):
            Image.new("RGB", (192, 108), color).save(self.photos/(name+".png"))
        with wave.open("music.wav", "wb") as stream:
            stream.setparams((2, 2, core.RATE, 0, "NONE", ""))
            stream.writeframes(bytes(core.RATE*4))

    def cmd(self, *args):
        result = agent_cli.execute(list(args))
        self.assertTrue(result["ok"], result)
        return result

    def draft(self):
        return self.cmd("create", "a.json", "--media", "사진", "--seconds", "0.5")

    def test_one_command_real_music_movie_and_gui_roundtrip(self):
        result = subprocess.run([sys.executable, "-B", CLI, "create", "--images", "사진",
                                 "--audio", "music.wav", "--title", "가족 여행", "--preset", "cinematic",
                                 "-o", "여행.mp4"], capture_output=True, encoding="utf8", timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertTrue(json.loads(result.stdout)["verified"])
        p = core.load_project("여행.json")
        self.assertEqual(p["texts"][0]["text"], "가족 여행")
        self.assertEqual([Path(a["path"]).name for a in p["assets"]], ["2.png", "10.png"])
        self.assertEqual([(c["start"], c["end"]) for c in p["images"]], [(0,15),(15,30)])
        self.assertTrue(p["images"][0]["motion"])
        self.assertEqual(self.cmd("verify","여행.mp4")["resolution"], "1920x1080")
        self.cmd("validate", "여행.json")
        self.cmd("preview", "여행.json", "--sheet", "3")
        with Image.open("여행.jpg") as im:
            self.assertEqual(im.size, (768,432))
        subprocess.run([bundled_tool("ffmpeg"), "-v","error","-xerror","-i","여행.mp4",
                        "-f","null","-"], check=True, timeout=30)

    def test_verify_rejects_truncated_faststart_movie(self):
        self.cmd("create", "--images", "사진", "--seconds", "0.5", "-o", "full.mp4")
        self.cmd("verify", "full.mp4")
        data = Path("full.mp4").read_bytes()
        Path("cut.mp4").write_bytes(data[:len(data) * 9 // 10])
        result = agent_cli.execute(["verify", "cut.mp4"])
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "INVALID_MP4")

    def test_short_video_loops_and_render(self):
        subprocess.run([bundled_tool("ffmpeg"), "-nostdin", "-v","error","-f","lavfi","-i",
                        "color=cyan:s=320x180:r=30:d=0.5","-c:v","libx264","short.mp4"], check=True, timeout=30)
        r = self.cmd("create", "--media", "short.mp4", "--audio", "music.wav", "--preset","shorts","-o","v.mp4")
        self.assertEqual(r["resolution"], "1080x1920")
        self.assertEqual(core.load_project("v.json")["videos"][0]["duration_frames"], 30)
        self.assertEqual(self.cmd("scan", "short.mp4")["videos"], 1)

    def test_stills_without_audio_and_pagination(self):
        self.draft()
        self.assertEqual(self.cmd("inspect","a.json","--fields","duration"), {"ok":True,"duration":1})
        result = self.cmd("inspect","a.json","--timeline","--from","0.5","--limit","1")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["clips"][0]["start"], .5)
        self.assertTrue(self.cmd("render","a.json")["verified"])
        self.assertEqual(self.cmd("scan","사진","--detail","--limit","1")["files"], ["사진/2.png"])

    def test_atomic_edits_and_revision(self):
        rev = self.draft()["revision"]
        path = Path("a.json")
        before = path.read_bytes()
        bad = [{"op":"title","text":"draft"},{"op":"volume","gain":-1}]
        self.assertFalse(agent_cli.execute(["apply","a.json","--ops",json.dumps(bad)])["ok"])
        self.assertEqual(before,path.read_bytes())
        self.cmd("edit","a.json","--title","Test","--dry-run")
        self.assertEqual(before,path.read_bytes())
        Path("ops.json").write_text(json.dumps([{"op":"title","text":"Trip"},{"op":"transition","type":"slide"}]))
        self.cmd("apply","a.json","--file","ops.json","--revision",rev)
        self.assertEqual(agent_cli.execute(["edit","a.json","--title","Oops","--revision",rev])["code"], "PROJECT_CHANGED")
        self.cmd("edit","a.json","--title","New")
        self.assertEqual([c["text"] for c in core.load_project(path)["texts"]], ["New"])
        self.assertEqual(self.cmd("history","a.json")["total"], 3)

    def test_subtitle_import(self):
        Path("caption.srt").write_text("1\n00:00:00,100 --> 00:00:00,800\nhello\n")
        Path("song.lrc").write_text("[ar:test]\n[00:00.00]first\n[00:00.50]second")
        self.draft()
        self.cmd("edit","a.json","--subtitles","caption.srt")
        self.cmd("edit","a.json","--subtitles","song.lrc")
        self.assertEqual([(t["start"],t["end"]) for t in core.load_project("a.json")["texts"]],
                         [(3,24),(0,15),(15,30)])

    def test_no_overwrite_or_escape(self):
        self.draft()
        before = Path("a.json").read_bytes()
        Path("done.mp4").write_bytes(b"keep")
        for args in (["create","a.json","--images","사진"], ["render","a.json","-o","done.mp4"],
                     ["scan",".."], ["scan","https://example.org"], ["preview","a.json","--sheet","200"],
                     ["apply","a.json","--ops",'[{"op":"exec"}]'], ["status","../bad"]):
            self.assertFalse(agent_cli.execute(args)["ok"], args)
        self.assertEqual(Path("a.json").read_bytes(), before)
        self.assertEqual(Path("done.mp4").read_bytes(), b"keep")
        data = json.loads(before)
        data["assets"][0]["path"] = "../outside.png"
        Path("bad.json").write_text(json.dumps(data))
        self.assertEqual(agent_cli.execute(["inspect","bad.json"])["code"],"OUTSIDE_WORKSPACE")

    def test_dry_run_does_not_publish(self):
        self.cmd("create","--media","사진","-o","a.mp4","--dry-run")
        self.assertFalse(Path("a.json").exists() or Path("a.mp4").exists())

    def test_batch_isolates_failures(self):
        rows = [["create","a.json","--images","missing"],["create","b.json","--images","사진"]]
        Path("jobs.json").write_text(json.dumps(rows))
        result = agent_cli.execute(["batch","--file","jobs.json"])
        self.assertEqual(result["failed"], 1)
        self.assertTrue(Path("b.json").exists())

    def test_mcp_stdio(self):
        requests = [("initialize",{}), ("notifications/initialized",{}), ("tools/list",{}),
                    ("tools/call",dict(name="video_create",arguments=dict(project="a.json",media="사진"))),
                    ("tools/call",dict(name="video_apply",arguments=dict(project="a.json",
                                    operations=[dict(op="title",text="여행")]))),
                    ("tools/call",dict(name="video_open",arguments={})) ]
        payload = "".join(json.dumps(dict(jsonrpc="2.0",method=m,params=p,**({} if i==1 else {"id":i})))+"\n"
                          for i,(m,p) in enumerate(requests))
        proc = subprocess.run([sys.executable,"-B",CLI,"mcp"],input=payload, capture_output=True,
                              encoding="utf8", check=True, timeout=30)
        replies = list(map(json.loads,proc.stdout.splitlines()))
        self.assertEqual(len(replies),5)
        self.assertEqual(len(replies[1]["result"]["tools"]),7)
        schemas = {t["name"]: t["inputSchema"] for t in replies[1]["result"]["tools"]}
        self.assertEqual(schemas["video_create"]["properties"]["preset"]["enum"], list(agent_cli.PRESETS))
        self.assertEqual(schemas["video_apply"]["required"], ["project", "operations"])
        self.assertEqual(schemas["video_inspect"]["properties"]["from"]["type"], "number")
        self.assertFalse(replies[3]["result"]["isError"])
        self.assertIn("error", replies[4])
        self.assertEqual(core.load_project("a.json")["texts"][0]["text"],"여행")

    def test_background_and_cancel(self):
        self.draft()
        for cancel in (True, False):
            workers = []
            launch = subprocess.Popen
            def start_worker(*args, **kwargs):
                workers.append(launch(*args, **kwargs))
                return workers[-1]
            with patch.object(agent_jobs.subprocess, "Popen", start_worker):
                result = self.cmd("render","a.json","--background")
            # Windows keeps the working directory locked until the worker exits.
            self.addCleanup(workers[0].wait, timeout=15)
            job = result["job"]
            if cancel:
                self.cmd("cancel",job)
            deadline = time.monotonic()+60
            while time.monotonic() < deadline:
                state = self.cmd("status",job)["state"]
                if state not in ("queued","rendering"):
                    break
                time.sleep(.1)
            self.assertEqual(state, "cancelled" if cancel else "done")
            self.assertEqual(Path("a.mp4").exists(), not cancel)

    def test_reply_byte_budget_does_not_scale_with_file_count(self):
        lengths = []
        for count in (10,1000):
            folder=Path(str(count))
            folder.mkdir()
            for n in range(count):
                (folder/f"{n}.png").hardlink_to(self.photos/"2.png")
            lengths.append(len(agent_cli.compact(self.cmd("scan",str(folder))).encode()))
        self.assertLessEqual(lengths[1]-lengths[0], 3)
        self.assertLess(lengths[1], 160)
        self.assertLess(len(agent_cli.compact(self.cmd("skill")).encode()), 1000)
        self.assertLess(len(agent_cli.compact(self.draft()).encode()), 160)
        self.assertLess(len(agent_cli.compact(self.cmd("inspect","a.json")).encode()), 200)

    def test_all_presets_and_scoped_edit(self):
        for preset in agent_cli.PRESETS:
            result = self.cmd("create", "a.json", "--images", "사진", "--preset", preset, "--dry-run")
            self.assertEqual(result["resolution"], "1080x1920" if preset == "shorts" else "1920x1080")
        self.draft()
        first = self.cmd("inspect","a.json","--timeline")["clips"][0]["id"]
        self.cmd("apply","a.json","--ops",json.dumps([dict(op="motion", target=first, type="gentle")]))
        self.assertEqual([c["motion"] for c in core.load_project("a.json")["images"]], [True,False])

    def test_quiet_and_bad_input_are_compact(self):
        result = self.cmd("create","a.json","--images","사진","--quiet")
        self.assertEqual(set(result), {"ok","project","revision"})
        self.assertIn("elapsed_ms", self.cmd("scan","사진","--verbose"))
        self.assertFalse(agent_cli.execute(["create","--unsupported"])["ok"])
        self.assertFalse(agent_cli.execute(["apply","a.json","--ops","not JSON"])["ok"])
        self.assertFalse(agent_cli.execute(["inspect","a.json","--limit","1000"])["ok"])

    def test_busy_status_file_retries_and_publishes_complete_json(self):
        entry = dict(job="1234567890abcdef", state="queued")
        agent_jobs.write(entry)
        entry.update(state="rendering", progress=5)
        replace = agent_jobs.os.replace
        attempts = []
        def busy_once(source, dest):
            attempts.append(dest)
            if len(attempts) == 1:
                raise PermissionError("reader busy")
            replace(source, dest)
        with patch.object(agent_jobs.os, "replace", side_effect=busy_once):
            agent_jobs.write(entry)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.cmd("status", entry["job"])["progress"], 5)
