"""Real Tk lifecycle checks for atomic project adoption and recovery drafts."""
import copy
import json
from functools import partial
import os
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest
import wave
from unittest.mock import patch

import editor_core as core
from editor_ui_v2 import EditorApp
from recovery_store import RecoveryStore


class RecoveryUITests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.work=Path(self.folder.name)
        env=patch.dict(os.environ, LOCALAPPDATA=self.folder.name);env.start();self.addCleanup(env.stop)
        self.root=tk.Tk();self.root.withdraw()
        self.app=EditorApp(self.root)
        self.addCleanup(self.dispose)

    def dispose(self):
        self.app._dispose_videos()
        self.app.media_executor.shutdown(wait=True,cancel_futures=True)
        for timer in self.root.tk.call("after","info"): self.root.tk.call("after","cancel",timer)
        self.root.destroy()

    def caption(self):
        return dict(id="t",start=0,end=30,text="saved",x=960,y=100,width=600,size=32)

    def test_invalid_open_preserves_project_and_undo(self):
        p=self.app.project; self.app.undo=[copy.deepcopy(p)]
        path=self.work/"invalid.json";path.write_text(json.dumps(dict(p,images=[3])))
        with patch("editor_session.filedialog.askopenfilename",return_value=str(path)), \
                patch("editor_session.messagebox.showerror") as error:
            self.app.open_project()
        error.assert_called_once();self.assertIs(self.app.project,p);self.assertEqual(len(self.app.undo),1)

    def test_legacy_probe_failure_does_not_replace_current_project(self):
        p=self.app.project
        legacy=core.fresh();legacy.update(_migrated=True,_migrated_v1=True)
        legacy["audio_assets"]=[dict(id="a",path="missing.wav",samples=0)]
        with patch("editor_session.filedialog.askopenfilename",return_value="old.json"), \
                patch.object(core,"load_project",return_value=legacy), \
                patch.object(core,"missing_media",return_value=[]), \
                patch.object(core,"probe_audio",side_effect=core.EditorError("probe failed")), \
                patch.object(self.app,"tool",return_value="ffprobe"), \
                patch("editor_session.messagebox.showerror") as error:
            self.app.open_project()
        error.assert_called_once();self.assertIs(self.app.project,p)

    def test_uncommitted_text_is_recovered_without_changing_live_document(self):
        item=self.caption();self.app.project["texts"]=[item]
        widget=tk.Text(self.root);widget.insert("1.0","draft text")
        self.app.text_draft=("t",widget)
        self.app._save_recovery()
        restored=core.load_project(self.app.recovery.path)
        self.assertEqual(restored["texts"][0]["text"],"draft text")
        self.assertEqual(item["text"],"saved");self.assertFalse(self.app.dirty)

    def test_failed_save_keeps_snapshot_successful_save_removes_it(self):
        self.app.recovery.save(self.app.project);snapshot=self.app.recovery.path
        self.app.project_file=self.work/"saved.json"
        with patch.object(core,"save_project",side_effect=core.EditorError("disk full")), \
                patch("editor_session.messagebox.showerror"):
            self.assertFalse(self.app.save_project())
        self.assertTrue(snapshot.exists())
        self.assertTrue(self.app.save_project());self.assertFalse(snapshot.exists())

    def test_orphan_snapshot_restores_as_unsaved_project(self):
        old=RecoveryStore(self.app.recovery.root)
        data=core.fresh();data["texts"]=[self.caption()];old.save(data)
        path=old.path;old.close()
        with patch("editor_session.messagebox.askyesno",return_value=True) as prompt:
            self.app._offer_recovery()
        prompt.assert_called_once();self.assertTrue(self.app.dirty);self.assertIsNone(self.app.project_file)
        self.assertEqual(self.app.project["texts"][0]["text"],"saved")
        self.assertTrue(self.app.recovery.path.exists());self.assertFalse(path.exists())

    def test_active_other_session_does_not_prompt(self):
        other=RecoveryStore(self.app.recovery.root)
        try:
            other.save(core.fresh())
            with patch("editor_session.messagebox.askyesno") as prompt:
                self.app._offer_recovery()
                prompt.assert_not_called()
        finally: other.close(discard=True)

    def audio_project(self, samples=100):
        asset = dict(id="a", path="a.wav", samples=samples)
        self.app.project["audio_assets"] = [asset]
        self.app.audio_generation_by_id["a"] = 1
        return asset

    def test_reanalysis_keeps_empty_track(self):
        self.audio_project()
        self.app.events.put(("audio_ready_v2", "a", 1, "a.pcm", [], 100, False))
        self.app._poll()
        self.assertEqual(self.app.project["audio_clips"], [])
        self.assertFalse(self.app.dirty)
        self.assertFalse(self.app.undo)

    def test_short_audio_preserves_valid_project(self):
        self.audio_project()
        self.app.project["audio_clips"] = [dict(core.audio_defaults("a", 0, 100), source_in=60)]
        original = copy.deepcopy(self.app.project)
        self.app.events.put(("audio_ready_v2", "a", 1, "a.pcm", [], 40, False))
        self.app._poll()
        core.validate_project(self.app.project)
        self.assertEqual(original, self.app.project)
        self.assertNotIn("a", self.app.audio_cache)

    def test_cached_audio_restores_metadata(self):
        asset = self.audio_project(0)
        self.app.audio_cache["a"] = dict(samples=100, path="a.wav")
        self.app._recheck_audio()
        self.assertEqual(asset["samples"], 100)

    def test_late_playback_events(self):
        old = object()
        with patch.object(self.app, "_stop_audio") as stop, patch("editor_ui_v2.messagebox.showerror") as error:
            self.app.events.put(("play_end", old))
            self.app.events.put(("play_error", "late", old))
            self.app._poll()
            stop.assert_not_called()
            error.assert_not_called()
            self.app.events.put(("play_end", self.app.play_stop))
            self.app._poll()
            stop.assert_called_once()

    def test_no_duplicate_recovery_and_retry(self):
        self.app.dirty = True
        with patch.object(self.app.recovery, "save", side_effect=[OSError(), None, None]) as save:
            for _ in range(3): self.app._save_recovery()
            self.assertEqual(save.call_count, 2)

    def test_first_import_places_clip_and_redo_recovers_samples(self):
        audio = self.work / "first.wav"
        audio.touch()
        with patch("editor_ui_v2.filedialog.askopenfilenames", return_value=[str(audio)]), \
                patch.object(self.app, "tool", return_value="tool"), \
                patch.object(core, "probe_audio", return_value=1), \
                patch.object(core, "analyze_audio_asset", return_value=("a.pcm", [], core.RATE)):
            self.app.choose_audio()
            self.app.media_executor.submit(lambda: None).result(timeout=3)
            self.app._poll()
        self.assertEqual(len(self.app.project["audio_clips"]), 1)
        self.app.undo_action()
        self.assertFalse(self.app.project["audio_clips"])
        self.app.redo_action()
        self.assertEqual(self.app.project["audio_assets"][0]["samples"], core.RATE)
        core.validate_project(self.app.project)

    def test_short_video_preserves_saved_range(self):
        asset = dict(id="v", path="v.mp4", frames=50)
        self.app.project["video_assets"] = [asset]
        self.app.project["videos"] = [core.video_defaults("v", 0, 50)]
        self.app.video_generation_by_id["v"] = 3
        self.app._handle_video_event(("video_ready", "v", 3, dict(frames=49)))
        self.assertEqual(asset["frames"], 50)
        self.assertNotIn("v", self.app.video_cache)
        core.validate_project(self.app.project)

    def test_short_replacement_rejected_before_adoption(self):
        original = self.app.project
        data = core.fresh()
        data["audio_assets"] = [dict(id="a", path="new.wav", samples=100)]
        data["audio_clips"] = [core.audio_defaults("a", 0, 100)]
        with patch.object(self.app, "tool", return_value="tool"), \
                patch.object(core, "probe_audio", return_value=1), \
                patch.object(core, "analyze_audio_asset", return_value=("a.pcm", [], 99)), \
                patch("editor_session.messagebox.showerror") as error:
            self.app._check_replacements(data, self.work/"open.json", [("audio","a")])
            deadline = time.monotonic() + 3
            while not error.called and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            error.assert_called_once()
        self.assertIs(self.app.project, original)

    def test_project_switch_does_not_wait_for_worker_or_adopt_old_results(self):
        started, release = threading.Event(), threading.Event()
        def worker():
            started.set()
            if not release.wait(4): raise AssertionError("Tk waited for worker")
            self.app.events.put(("audio_ready_v2", "a", 1, "old.pcm", [], 100, True))
        self.audio_project()
        future = self.app.media_executor.submit(worker)
        try:
            self.assertTrue(started.wait(2))
            self.app.new_project()
            self.assertFalse(future.done())
        finally:
            release.set()
        future.result(timeout=2)
        self.app._poll()
        self.assertFalse(self.app.audio_cache)
        self.assertFalse(self.app.project["audio_assets"])

    def test_same_id_cancellation_is_separate(self):
        with patch.object(self.app, "tool", return_value="tool"), \
                patch.object(self.app.media_executor, "submit"):
            self.app._analyze_asset(dict(id="same", path="a.wav"))
            self.app._prepare_video(dict(id="same", path="v.mp4"))
            jobs = self.app.media_job_cancels
            self.assertIsNot(jobs["audio", "same"], jobs["video", "same"])
            self.app.cancel_job()
            self.assertTrue(all(job.is_set() for job in jobs.values()))

    def test_replacement_with_longer_audio_keeps_trim(self):
        path = self.work / "replacement.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((2, 2, core.RATE, 0, "NONE", ""))
            audio.writeframes(bytes(4 * core.RATE))
        data = core.fresh()
        data["audio_assets"] = [dict(id="a", path=str(path), samples=100)]
        data["audio_clips"] = [dict(core.audio_defaults("a", 0, 100), source_in=60)]
        target = self.work / "open.json"
        analyze = partial(core.analyze_audio_asset, cache_dir=self.work / "cache")
        with patch.object(core, "analyze_audio_asset", analyze), patch("editor_session.messagebox.showerror") as error:
            self.app._check_replacements(data, target, [("audio", "a")])
            deadline = time.monotonic() + 10
            while "a" not in self.app.audio_cache and not error.called and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            error.assert_not_called()
        self.assertEqual(self.app.project_file, target)
        self.assertEqual(self.app.audio_cache["a"]["samples"], core.RATE)
        clip = self.app.project["audio_clips"][0]
        self.assertEqual((clip["source_in"], clip["source_out"]), (60, 100))
        self.assertTrue(self.app.dirty)
        core.validate_project(self.app.project)
