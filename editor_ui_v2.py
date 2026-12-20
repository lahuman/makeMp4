"""Clip-based Tk editor. All UI changes stay on Tk's thread."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
import math
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from types import SimpleNamespace

from PIL import Image, ImageOps, ImageTk

import disk_cache
import editor_core as core
import video_media
from editor_ui import EditorApp as BaseEditor, UI_COLORS, clock
from studio_theme import rounded_clip
from editor_session import ProjectSessionMixin
import media_runtime as runtime


class EditorApp(ProjectSessionMixin, BaseEditor):
    def __init__(self, root):
        self.cache_owner = object()
        self.audio_cache = {}
        self.video_cache = {}
        self.video_cancel = threading.Event()
        self.video_generation_by_id = {}
        self.video_pending = {}
        self.video_progress = {}
        self.media_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-import")
        self.audio_pending = {}
        self.media_job_cancels = {}
        self.layer_cache = core.LayerCache(16*1024*1024)
        self.preview_cancel = threading.Event()
        self.preview_requests = queue.Queue(maxsize=1)
        self.preview_thread = None
        self.preview_requested = None
        self.video_preview_key = None
        self.video_preview_picture = None
        self.silent_playback = False
        self.audio_generation_by_id = {}
        self.audio_token = 0
        self.library_drag = None
        self._drag_scroll_job = None
        self.composition_dialog = None
        self.composition_rows = {}
        self.text_draft = None
        self.clipboard_clip = None
        self.revision = 0
        self.motion_key = tk.StringVar(value="from")
        super().__init__(root)
        self.drag = None
        self.pcm = None
        self.bins = []
        self.text_source = ttk.Label(self.timeline_bar, text="문구 드래그 ↘",
                                     style="Drag.TLabel", cursor="fleur")
        if not self.narrow:
            self.text_source.pack(side="left", padx=6)
        self.arrange_button = ttk.Menubutton(self.timeline_bar, text="이어 붙이기")
        self.arrange_button.pack(side="left", padx=4)
        self.arrange_menu = tk.Menu(self.arrange_button, tearoff=False,
                                   bg=UI_COLORS["surface"], fg=UI_COLORS["text"],
                                   activebackground=UI_COLORS["primary_tint"], activeforeground=UI_COLORS["primary"])
        for label, command in (("이미지 모두 이어 붙이기", self.append_all_images),
                               ("음악 모두 이어 붙이기", self.append_all_audio),
                               ("영상 모두 이어 붙이기", self.append_all_videos)):
            self.arrange_menu.add_command(label=label, command=command)
        self.arrange_button.configure(menu=self.arrange_menu)
        self.clip_edit_button = ttk.Menubutton(self.timeline_bar, text="클립 편집")
        self.clip_edit_button.pack(side="left", padx=4)
        self.clip_edit_menu = tk.Menu(self.clip_edit_button, tearoff=False)
        self.clip_edit_menu.add_command(label="재생 위치에서 분할", accelerator="S", command=self.split_selected)
        self.clip_edit_menu.add_command(label="선택 클립 삭제", accelerator="Delete", command=self.delete_selected)
        self.clip_edit_menu.add_separator()
        self.clip_edit_menu.add_command(label="재생 위치의 전체 빈 구간 닫기", command=self.close_gap)
        self.clip_edit_button.configure(menu=self.clip_edit_menu)
        self.root.bind("<s>", lambda e: self._shortcut(e, self.split_selected))
        self.root.bind("<S>", lambda e: self._shortcut(e, self.split_selected))
        self.preview_actions = ttk.Frame(self.preview.master, style="Workspace.TFrame")
        self.preview_actions.pack(fill="x", padx=18, pady=(0, 4), after=self.preview)
        self.visual_action_buttons = []
        for label, action in (("맞춤", lambda: self._image_preset("fit")),
                              ("채움", lambda: self._image_preset("fill")),
                              ("↻ 90°", lambda: self._orient_visual("rotation")),
                              ("좌우 반전", lambda: self._orient_visual("flip_h")),
                              ("상하 반전", lambda: self._orient_visual("flip_v"))):
            button = ttk.Button(self.preview_actions, text=label, style="Quiet.TButton", command=action)
            button.pack(side="left", padx=(0, 3)); self.visual_action_buttons.append(button)
        self.root.bind("<Control-c>", lambda e: self._shortcut(e, self.copy_selected))
        self.root.bind("<Control-v>", lambda e: self._shortcut(e, self.paste_clip))
        self.timeline_menu = tk.Menu(self.root, tearoff=False, bg=UI_COLORS["surface"],
                                     fg=UI_COLORS["text"], activebackground=UI_COLORS["primary_tint"])
        self.timeline_menu.add_command(label="복사", accelerator="Ctrl+C", command=self.copy_selected)
        self.timeline_menu.add_command(label="재생 위치에 붙여넣기", accelerator="Ctrl+V", command=self.paste_clip)
        self.timeline_menu.add_separator()
        self.timeline_menu.add_command(label="재생 위치에서 분할", accelerator="S", command=self.split_selected)
        self.timeline_menu.add_command(label="재생 위치의 전체 빈 구간 닫기", command=self.close_gap)
        self.timeline.bind("<Button-3>", self._timeline_context)
        self.media_menu = tk.Menu(self.root, tearoff=False, bg=UI_COLORS["surface"],
                                  fg=UI_COLORS["text"], activebackground=UI_COLORS["primary_tint"])
        self.media_menu.add_command(label="재생 위치에 추가", command=self.add_selected_asset)
        self.media_menu.add_command(label="미디어 삭제", command=self.delete_media)
        self.text_source.bind("<ButtonPress-1>", lambda e: self._library_start("text", None, e))
        self.preview.bind("<Alt-MouseWheel>", self._image_wheel)
        self.preview.bind("<Motion>", self._preview_hover)
        self.timeline.bind("<Motion>", self._timeline_hover)
        self.root.bind_all("<B1-Motion>", self._library_motion_anywhere, add="+")
        self.root.bind("<FocusOut>", self._window_focus_out, add="+")
        self.status.set("음원과 이미지를 등록하세요. 목록에서 타임라인으로 끌어 놓을 수 있습니다.")
        self._refresh()

        self._init_recovery()

    def _window_focus_out(self, event):
        if event.widget is self.root:
            self.root.after_idle(self._cancel_on_focus_loss)

    def _cancel_on_focus_loss(self):
        if self.root.winfo_exists() and self.root.focus_displayof() is None and (self.drag or self.library_drag):
            self._cancel_drag_scroll()
            self.drag = None; self.library_drag = None; self.draw_timeline()

    def _editable(self):
        return super()._editable()

    def _change(self):
        super()._change()
        self.revision += 1

    def _duration_refresh(self):
        self.duration = core.duration_seconds(self.project)
        self.position = min(self.position, self.duration)

    def _refresh(self, properties=True):
        self._duration_refresh()
        signature = (tuple((a["id"], a["path"], a["id"] in self.video_cache or a["id"] in self.audio_cache)
                           for a in self.project["assets"] + self.project.get("video_assets", []) + self.project["audio_assets"]),
                     self.project_search.get(), self.library_view.get())
        if signature != self._library_signature: self._refresh_library()
        self.draw_timeline(); self.render_preview()
        if properties: self._show_properties()
        self.duration_label.configure(text="영상 " + clock(self.duration))
        self.audio_info.configure(text=f"음원 {len(self.project['audio_assets'])}개 · 클립 {len(self.project['audio_clips'])}개")
        self.time_label.set(clock(self.position) + " / " + clock(self.duration))
        self.root.title(("● " if self.dirty else "") + "선율담")
        self._refresh_project_heading()
        if self.composition_dialog and self.composition_dialog.winfo_exists():
            self._refresh_composition()

    def _commit_text_draft(self):
        draft = self.text_draft
        if not draft: return
        ident, widget = draft
        try: value = widget.get("1.0", "end-1c")
        except tk.TclError: self.text_draft = None; return
        item = next((t for t in self.project["texts"] if t["id"] == ident), None)
        if item and item["text"] != value and self._editable():
            self._change(); item["text"] = value
            self.render_preview(); self.draw_timeline()

    def _prop_text(self, item, parent=None):
        parent = parent or self.properties
        ttk.Label(parent, text="문구 (여러 줄)").pack(anchor="w")
        box = tk.Text(parent, height=4, wrap="word", font=("Malgun Gothic", 10),
                      bg=UI_COLORS["surface"], fg=UI_COLORS["text"],
                      insertbackground=UI_COLORS["text"], relief="solid", bd=1,
                      highlightthickness=1, highlightbackground=UI_COLORS["border"],
                      highlightcolor=UI_COLORS["primary"])
        box.insert("1.0", item["text"]); box.pack(fill="x")
        self.text_draft = (item["id"], box)
        box.bind("<FocusOut>", lambda e: self.root.after_idle(self._commit_text_draft))
        box.bind("<Control-Return>", lambda e: (self._commit_text_draft(), "break"))

    def _populate_properties(self):
        self._commit_text_draft()
        item = self._selected()
        if not item or self.selection[0] == "text":
            return super()._populate_properties()
        for child in self.properties.winfo_children(): child.destroy()
        kind = self.selection[0]
        if kind == "image" and not item.get("motion"):
            self.motion_key.set("from")
        if kind == "video":
            asset = next((a for a in self.project["video_assets"] if a["id"] == item["asset"]), None)
            ttk.Label(self.properties, text=Path(asset["path"]).name if asset else "영상 없음",
                      style="PanelTitle.TLabel", wraplength=250).pack(anchor="w")
            self._property_heading("표시 시간과 원본 구간")
            self._prop_fields((("시작 · 초", f"{item['start']/core.FPS:.3f}", "start_seconds"),
                               ("끝 · 초", f"{item['end']/core.FPS:.3f}", "end_seconds")))
            self._prop_fields((("원본 시작 · 초", f"{item['source_in_frame']/core.FPS:.3f}", "source_in_seconds"),
                               ("원본 끝 · 초", f"{item['source_out_frame']/core.FPS:.3f}", "source_out_seconds")))
            cycle = item["source_out_frame"] - item["source_in_frame"]
            repeats = (item["end"] - item["start"] + item.get("loop_offset_frame", 0) + cycle - 1) // cycle
            ttk.Label(self.properties, text="루프 횟수 (1회 = 한 번 재생)").pack(anchor="w", pady=(6, 0))
            repeat_row = ttk.Frame(self.properties); repeat_row.pack(fill="x", pady=3)
            repeat_entry = ttk.Entry(repeat_row, width=8)
            repeat_entry.insert(0, str(repeats)); repeat_entry.pack(side="left", fill="x", expand=True)
            apply_repeats = lambda: self._commit("loop_count", repeat_entry.get(), item["id"])
            ttk.Button(repeat_row, text="횟수 적용", command=apply_repeats).pack(side="left", padx=(4, 0))
            repeat_entry.bind("<Return>", lambda e: apply_repeats())
            ttk.Label(self.properties, text="클립을 늘리면 원본 사용 구간이 반복됩니다. 마지막 반복은 중간에 끝날 수 있습니다.",
                      style="Muted.TLabel", wraplength=245).pack(anchor="w", pady=4)
            self._property_heading("화면 배치")
            actions = ttk.Frame(self.properties); actions.pack(fill="x", pady=6)
            ttk.Button(actions, text="뒤로 보내기", command=lambda: self._move_image_layer(-1)).pack(side="left")
            ttk.Button(actions, text="앞으로 가져오기", command=lambda: self._move_image_layer(1)).pack(side="left", padx=4)
            for label, key in (("가로 중심", "image_x"), ("세로 중심", "image_y"), ("배율 %", "image_zoom")):
                self._prop_entry(label, str(item["from"][key[6:]]), key)
            presets = ttk.Frame(self.properties); presets.pack(fill="x", pady=5)
            for label, preset in (("화면 맞춤", "fit"), ("화면 채움", "fill")):
                ttk.Button(presets, text=label, command=lambda p=preset: self._image_preset(p)).pack(side="left", padx=2)
            self._property_heading("원본 소리")
            enabled = tk.BooleanVar(value=item.get("audio_enabled", False))
            ttk.Checkbutton(self.properties, text="원본 소리 켜기", variable=enabled,
                            state="normal" if asset and asset.get("has_audio") else "disabled",
                            command=lambda: self._commit("audio_enabled", enabled.get(), item["id"])).pack(anchor="w", pady=6)
            self._prop_entry("원본 소리 음량 % (0~200)", str(round(item.get("audio_gain", 1)*100)), "video_gain")
            for label, key in (("페이드 인 (초)", "fade_in_seconds"), ("페이드 아웃 (초)", "fade_out_seconds")):
                self._prop_entry(label, f"{item.get(key.replace('seconds','samples'),0)/core.RATE:.3f}", key)
            return
        if kind == "audio":
            asset = next((a for a in self.project["audio_assets"] if a["id"] == item["asset"]), None)
            ttk.Label(self.properties, text=Path(asset["path"]).name if asset else "음원 없음",
                      style="PanelTitle.TLabel", wraplength=250).pack(anchor="w")
            self._property_heading("표시 시간과 원본 구간")
            self._prop_entry("타임라인 시작 (초)", f"{item['start_sample']/core.RATE:.3f}", "start_seconds")
            self._prop_fields((("원본 시작 · 초", f"{item['source_in']/core.RATE:.3f}", "source_in_seconds"),
                               ("원본 끝 · 초", f"{item['source_out']/core.RATE:.3f}", "source_out_seconds")))
            self._property_heading("음량")
            self._prop_entry("음량 % (0~200)", str(round(item.get("gain", 1)*100)), "gain_percent")
            muted = tk.BooleanVar(value=item.get("muted", False))
            ttk.Checkbutton(self.properties, text="음소거", variable=muted,
                            command=lambda: self._commit("audio_muted", muted.get(), item["id"])).pack(anchor="w", pady=4)
            self._property_heading("페이드")
            self._prop_fields((("페이드 인 · 초", f"{item.get('fade_in_samples', 0)/core.RATE:.3f}", "fade_in_seconds"),
                               ("페이드 아웃 · 초", f"{item.get('fade_out_samples', 0)/core.RATE:.3f}", "fade_out_seconds")))
            ttk.Label(self.properties, text="0초로 설정하면 페이드를 끕니다. 짧은 클립에서는 클립 길이까지만 적용합니다.",
                      style="Muted.TLabel", wraplength=245).pack(anchor="w", pady=6)
            return
        asset = next((a for a in self.project["assets"] if a["id"] == item["asset"]), None)
        ttk.Label(self.properties, text=Path(asset["path"]).name if asset else "이미지 없음",
                  style="PanelTitle.TLabel", wraplength=250).pack(anchor="w")
        ttk.Label(self.properties, text="화면 클립 · 이미지", style="Muted.TLabel").pack(anchor="w", pady=(4, 0))
        self._property_heading("표시 시간")
        self._prop_fields((("시작 · 초", f"{item['start']/core.FPS:.3f}", "start_seconds"),
                           ("끝 · 초", f"{item['end']/core.FPS:.3f}", "end_seconds")))
        self._property_heading("화면 배치")
        state = item[self._image_edit_key(item)]
        self._prop_entry("배율 %", str(round(state["zoom"])), "image_zoom")
        presets = ttk.Frame(self.properties, style="Panel.TFrame")
        presets.pack(fill="x")
        for index, (label, preset) in enumerate((("화면 맞춤", "fit"), ("화면 채움", "fill"))):
            ttk.Button(presets, text=label, command=lambda name=preset: self._image_preset(name)).grid(
                row=index//2, column=index%2, sticky="ew", padx=(0, 4) if index%2 == 0 else (4, 0), pady=4)
        presets.columnconfigure(0, weight=1)
        presets.columnconfigure(1, weight=1)
        self._property_heading("이미지 전환")
        effects = {"cut":"즉시 전환", "dissolve":"크로스 디졸브", "fade_black":"검정 페이드", "slide":"좌우 슬라이드"}
        current = tk.StringVar(value=effects.get(item.get("transition", {}).get("type", "cut"), "즉시 전환"))
        combo = ttk.Combobox(self.properties, values=list(effects.values()), textvariable=current, state="readonly")
        combo.pack(fill="x")
        combo.bind("<<ComboboxSelected>>", lambda e: self._commit("transition_type",
                    next(k for k,v in effects.items() if v == current.get()), item["id"]))
        self._prop_entry("전환 길이 (초)", f"{item['transition']['frames']/core.FPS:.3f}", "transition_seconds")
        effect, length, previous = core.transition_info(self.project, item)
        if item["transition"]["type"] != "cut" and effect == "cut":
            ttk.Label(self.properties, text="앞 이미지와 맞닿을 때 전환이 적용됩니다.",
                      style="Muted.TLabel", wraplength=245).pack(anchor="w")
        self._property_group("image_advanced", "움직임과 레이어", lambda box: self._build_image_advanced(box, item))

    def _build_image_advanced(self, box, item):
        state = item[self._image_edit_key(item)]
        self._prop_fields((("가로 중심", str(round(state["x"])), "image_x"),
                           ("세로 중심", str(round(state["y"])), "image_y")), box)
        layer_actions = ttk.Frame(box); layer_actions.pack(fill="x", pady=(0, 8))
        ttk.Button(layer_actions, text="뒤로", command=lambda: self._move_image_layer(-1)).pack(side="left")
        ttk.Button(layer_actions, text="앞으로", command=lambda: self._move_image_layer(1)).pack(side="left", padx=4)
        ttk.Button(box, text="가운데 정렬", command=lambda: self._image_preset("center")).pack(fill="x", pady=3)
        ttk.Button(box, text="배치 초기화", command=lambda: self._image_preset("reset")).pack(fill="x", pady=3)
        motion = tk.BooleanVar(value=item.get("motion", False))
        ttk.Checkbutton(box, text="시작→끝 움직임", variable=motion,
                        command=lambda: self._commit("motion", motion.get(), item["id"])).pack(anchor="w", pady=8)
        ttk.Label(box, text="편집할 상태", style="Muted.TLabel").pack(anchor="w", pady=(0, 4))
        state_labels = {"from": "시작 상태", "to": "끝 상태"}
        selected_state = tk.StringVar(value=state_labels[self._image_edit_key(item)])
        combo = ttk.Combobox(box, values=tuple(state_labels.values()), textvariable=selected_state,
                             state="readonly" if item.get("motion") else "disabled")
        combo.pack(fill="x")
        combo.bind("<<ComboboxSelected>>", lambda e: self._select_image_state(
            next(key for key, label in state_labels.items() if label == selected_state.get())))
        ttk.Label(box, text="움직임 속도", style="Muted.TLabel").pack(anchor="w", pady=(8, 4))
        easing_labels = {"smooth": "부드럽게", "linear": "일정하게"}
        ease = tk.StringVar(value=easing_labels[item.get("easing", "smooth")])
        combo = ttk.Combobox(box, values=tuple(easing_labels.values()), textvariable=ease, state="readonly")
        combo.pack(fill="x")
        combo.bind("<<ComboboxSelected>>", lambda e: self._commit("easing",
                   next(key for key, label in easing_labels.items() if label == ease.get()), item["id"]))

    def _toggle_property_group(self, key):
        self._commit_text_draft()
        super()._toggle_property_group(key)

    def _commit(self, key, raw, selected_id=None):
        self._commit_text_draft()
        if key == "text": return
        item = self._selected()
        if not item or (selected_id and item["id"] != selected_id) or not self._editable(): return
        kind = self.selection[0]
        if kind == "text":
            if key in ("start_seconds", "end_seconds"):
                try:
                    field="start" if key=="start_seconds" else "end"
                    value=max(0,round(float(raw)*core.FPS))
                    if (field=="start" and value>=item["end"]) or (field=="end" and value<=item["start"]):
                        raise ValueError("끝 시각은 시작 시각보다 뒤여야 합니다.")
                    if item[field]!=value:
                        self._change(); item[field]=value; self._refresh()
                except ValueError as e: messagebox.showerror("입력 오류",str(e))
                return
            return super()._commit(key, raw, selected_id)
        trial = copy.deepcopy(item)
        try:
            if kind == "video":
                asset = next(a for a in self.project["video_assets"] if a["id"] == item["asset"])
                if key == "audio_enabled": trial[key] = bool(raw) and asset.get("has_audio", False)
                else:
                    value = float(raw)
                    if not math.isfinite(value): raise ValueError("유한한 숫자를 입력하세요.")
                    if key == "start_seconds": trial["start"] = max(0, round(value*core.FPS))
                    elif key == "end_seconds":
                        if round(value*core.FPS) == item["end"]: return
                        trial["duration_frames"] = round(value*core.FPS) - trial["start"]
                    elif key in ("source_in_seconds", "source_out_seconds"):
                        cycle = item["source_out_frame"] - item["source_in_frame"]
                        field = key.replace("seconds", "frame")
                        if round(value*core.FPS) == item[field]: return
                        trial[field] = round(value*core.FPS)
                        if "duration_frames" in item:
                            new_cycle = trial["source_out_frame"] - trial["source_in_frame"]
                            trial["duration_frames"] = max(1, round(item["duration_frames"]*new_cycle/cycle))
                            trial["loop_offset_frame"] = 0
                    elif key == "loop_count":
                        if not value.is_integer() or value < 1:
                            raise ValueError("루프 횟수는 1 이상의 정수입니다.")
                        trial["duration_frames"] = (trial["source_out_frame"]-trial["source_in_frame"]) * int(value)
                        trial["loop_offset_frame"] = 0
                    elif key == "video_gain":
                        if not 0 <= value <= 200: raise ValueError("음량은 0~200%입니다.")
                        trial["audio_gain"] = value/100
                    elif key in ("fade_in_seconds", "fade_out_seconds"):
                        if value < 0: raise ValueError("페이드는 0초 이상입니다.")
                        trial[key.replace("seconds", "samples")] = round(value*core.RATE)
                        trial.pop("envelope_length_samples", None); trial.pop("envelope_offset_samples", None)
                    elif key in ("image_x", "image_y", "image_zoom"):
                        trial["from"][key[6:]] = max(10, min(500, value)) if key == "image_zoom" else value
                        trial["to"] = dict(trial["from"])
                    else: return
                trial["end"] = core.video_end(trial)
                if not core.valid_video(self.project, trial): raise ValueError("원본 사용 구간과 타임라인 길이를 확인하세요.")
            elif kind == "audio":
                asset = next(a for a in self.project["audio_assets"] if a["id"] == item["asset"])
                number = float(raw)
                if not math.isfinite(number): raise ValueError("유한한 숫자를 입력하세요.")
                value = round(number * core.RATE)
                if key == "gain_percent":
                    if not 0 <= number <= 200: raise ValueError("음량은 0~200%입니다.")
                    trial["gain"] = number/100
                elif key == "audio_muted": trial["muted"] = bool(raw)
                elif key == "start_seconds": trial["start_sample"] = max(0, value)
                elif key == "source_in_seconds": trial["source_in"] = max(0, value)
                elif key == "source_out_seconds": trial["source_out"] = min(asset.get("samples", 0), value)
                elif key in ("fade_in_seconds", "fade_out_seconds"):
                    if value < 0: raise ValueError("페이드 시간은 0초 이상이어야 합니다.")
                    trial[key.replace("seconds", "samples")] = value
                    trial.pop("envelope_length_samples", None); trial.pop("envelope_offset_samples", None)
                else: return
                if not core.valid_audio(self.project, trial, item["id"]): raise ValueError("음원 사용 구간이 잘못되었습니다.")
            else:
                if key in ("start_seconds", "end_seconds"):
                    trial["start" if key == "start_seconds" else "end"] = max(0, round(float(raw) * core.FPS))
                    if trial["end"] <= trial["start"]: raise ValueError("이미지 클립 길이는 0보다 커야 합니다.")
                elif key in ("image_x", "image_y", "image_zoom"):
                    field = key[6:]
                    value = float(raw)
                    if not math.isfinite(value): raise ValueError("유한한 숫자를 입력하세요.")
                    trial[self._image_edit_key(item)][field] = max(10, min(500, value)) if field == "zoom" else value
                elif key in ("transition_type", "transition_seconds"):
                    trial["transition"].pop("source", None); trial["transition"].pop("offset_frames", None)
                    if key == "transition_type": trial["transition"]["type"] = raw
                    else: trial["transition"]["frames"] = max(1, round(float(raw) * core.FPS))
                elif key in ("motion", "easing"): trial[key] = raw
                else: return
            if trial != item:
                self._change(); item.update(trial)
                if key in ("image_x", "image_y", "image_zoom"):
                    self._refresh(False); self._sync_preview_properties()
                else: self._refresh()
        except (ValueError, OverflowError, StopIteration) as e:
            messagebox.showerror("입력 오류", "시간과 겹침을 확인하세요.\n" + str(e))

    def _selected(self):
        if not self.selection: return None
        kind, ident = self.selection
        table = {"image": self.project["images"], "audio": self.project["audio_clips"],
                 "video": self.project.get("videos", []),
                 "text": self.project["texts"]}
        return next((item for item in table[kind] if item["id"] == ident), None)

    def _image_preset(self, preset):
        item = self._selected()
        if not item or self.selection[0] not in ("image", "video") or not self._editable(): return
        trial = copy.deepcopy(item)
        output_width, output_height = core.project_size(self.project)
        state = trial[self._image_edit_key(item)]
        if preset in ("fit", "reset"):
            state.update(x=output_width/2, y=output_height/2, zoom=100)
            trial.pop("legacy_native", None)
        elif preset == "center": state.update(x=output_width/2, y=output_height/2)
        else:
            if self.selection[0] == "video":
                asset = next(a for a in self.project["video_assets"] if a["id"] == item["asset"])
                width, height = asset["width"], asset["height"]
            else:
                asset = next(a for a in self.project["assets"] if a["id"] == item["asset"])
                with Image.open(asset["path"]) as source:
                    width, height = ImageOps.exif_transpose(source).size
            if item.get("rotation", 0) % 180 == 90: width, height = height, width
            ratio = max(output_width / width, output_height / height)
            fit = min(output_width / width, output_height / height)
            state.update(x=output_width/2, y=output_height/2, zoom=min(500, ratio / fit * 100))
            trial.pop("legacy_native", None)
        if preset == "reset":
            trial["from"] = dict(state); trial["to"] = dict(state); trial["motion"] = False
            trial.update(rotation=0, flip_h=False, flip_v=False)
        if self.selection[0] == "video": trial["to"] = dict(trial["from"])
        if trial != item:
            self._change(); item.update(trial); self._refresh()

    def _orient_visual(self, field):
        self._commit_text_draft()
        item = self._selected()
        if not item or self.selection[0] not in ("image", "video") or not self._editable(): return
        self._stop_audio(); self._change()
        item[field] = (item.get(field, 0)+90) % 360 if field == "rotation" else not item.get(field, False)
        self._refresh()

    def _move_image_layer(self, direction):
        item = self._selected()
        if not item or self.selection[0] not in ("image", "video") or not self._editable(): return
        images = core.visual_clips(self.project)
        index = images.index(item)
        other = index + direction
        if not 0 <= other < len(images): return
        self._change()
        images[index], images[other] = images[other], images[index]
        for index, clip in enumerate(images): clip["order"] = index
        self.project["images"] = [c for c in images if "source_in_frame" not in c]
        self._refresh()

    def _image_wheel(self, event):
        item = self._selected()
        if not item or self.selection[0] not in ("image", "video"): return
        key = self._image_edit_key(item)
        value = item[key]["zoom"] * (1.08 if event.delta > 0 else 1/1.08)
        self._commit("image_zoom", value, item["id"])
        return "break"

    def _image_edit_key(self, item):
        return "from" if "source_in_frame" in item or not item.get("motion") else self.motion_key.get()

    def _select_image_state(self, key):
        item = self._selected()
        if not item or self.selection[0] != "image" or not self._editable(): return
        self._stop_audio()
        self.motion_key.set(key)
        self.seek((item["start"] if key == "from" else item["end"]-1)/core.FPS)
        self._show_properties()

    def _sync_preview_properties(self):
        item = self._selected()
        if not item: return
        if self.selection[0] in ("image", "video"):
            state = item[self._image_edit_key(item)]
            values = {"image_"+key: str(round(state[key], 2)) for key in ("x", "y", "zoom")}
        else:
            values = {key: str(item[key]) for key in ("x", "y", "width") if key in item}
        for key, value in values.items():
            entry = self.property_entries.get(key)
            if entry is not None and entry.winfo_exists():
                if entry.get() != value:
                    entry.delete(0, "end"); entry.insert(0, value)
                entry._property_value = value

    def _dispose_pcm(self):
        self.play_stop.set()
        self.audio_cache.clear()

    def choose_video(self):
        if not self._editable(): return
        paths = filedialog.askopenfilenames(filetypes=[("영상", "*.mp4 *.mov *.mkv *.webm")])
        known = {str(Path(a["path"]).resolve()).casefold() for a in self.project["video_assets"]}
        added = []
        for path in paths:
            resolved = str(Path(path).resolve())
            if resolved.casefold() in known: continue
            if Path(path).suffix.lower() not in core.VIDEO_EXTS or not Path(path).is_file(): continue
            added.append({"id": core.uid(), "path": resolved})
            known.add(resolved.casefold())
        if not added: return
        self._commit_text_draft(); self._change()
        self.project["video_assets"].extend(added)
        for asset in added: self._prepare_video(asset)
        self._refresh()

    def _prepare_video(self, asset):
        if asset["id"] in self.video_pending: return
        try: ffmpeg, ffprobe = self.tool("ffmpeg"), self.tool("ffprobe")
        except core.EditorError as e: messagebox.showerror("영상 오류", str(e)); return
        if self.video_cancel.is_set(): self.video_cancel = threading.Event()
        self.audio_token += 1
        token = self.audio_token
        self.video_generation_by_id[asset["id"]] = token
        self.video_pending[asset["id"]] = token
        self.video_progress[asset["id"]] = (0, "영상 정보 확인")
        cancel = threading.Event()
        self.media_job_cancels[("video", asset["id"])] = cancel
        ident, path = asset["id"], asset["path"]
        self._update_video_import_display()
        def worker():
            try:
                if cancel.is_set() or self.video_generation_by_id.get(ident) != token:
                    raise core.EditorError("영상 분석을 취소했습니다.")
                prepared = video_media.prepare_video(path, ffmpeg, ffprobe, cancel,
                    progress=lambda percent, stage: self.events.put(("video_progress", ident, token, percent, stage)))
                self.events.put(("video_ready", ident, token, prepared))
            except Exception as e:
                runtime.log_failure("video_import", e)
                self.events.put(("video_error", ident, token, str(e)))
        self.media_executor.submit(disk_cache.run_import, self.cache_owner, worker)

    def _recheck_videos(self):
        for asset in self.project.get("video_assets", []):
            if asset["id"] in self.video_cache:
                self._apply_video_metadata(asset, self.video_cache[asset["id"]])
            else: self._prepare_video(asset)

    def _apply_video_metadata(self, asset, prepared):
        if any(c["asset"] == asset["id"] and c["source_out_frame"] > prepared["frames"]
               for c in self.project["videos"]):
            self.video_cache.pop(asset["id"], None)
            self.status.set("영상이 사용 구간보다 짧습니다. 기존 편집 구간을 유지했습니다. 원본을 다시 연결하세요.")
            return False
        self._video_metadata(asset, prepared)
        return True

    @staticmethod
    def _video_metadata(asset, prepared):
        asset.update({key:prepared[key] for key in ("width","height","frames","video_stream","audio_stream",
                                                   "has_audio","rotation","video_start","audio_start")})
        asset.update({key: prepared.get(key, "unknown") for key in
                      ("color_transfer", "color_primaries", "color_space", "color_range")})
        asset["decode_origin"] = copy.deepcopy(prepared.get("decode_origin"))

    def _video_job_finished(self, ident):
        self.media_job_cancels.pop(("video", ident), None)
        self.video_pending.pop(ident, None)
        self.video_progress.pop(ident, None)
        if self.video_pending:
            self._update_video_import_display()
        else:
            self.progressbar.stop(); self.cancel_button.configure(state="disabled"); self._show_job_controls()
            self._update_audio_import_display()

    def _update_audio_import_display(self):
        if self.video_pending:
            self._update_video_import_display()
        elif self.audio_pending:
            self.cancel_button.configure(state="normal")
            self.progressbar.configure(mode="indeterminate"); self.progressbar.start(12)
            self._show_job_controls(running=True)
            self.status.set(f"음원 분석 중… 남은 파일 {len(self.audio_pending)}개")

    def _update_video_import_display(self):
        for ident, (label, name) in getattr(self, "library_video_progress", {}).items():
            label.configure(text=f"▷ {name}\n{self._video_import_caption(ident)}")
        if not self.video_pending: return
        ident = next(iter(self.video_pending))
        percent, stage = self.video_progress[ident]
        asset = next((a for a in self.project["video_assets"] if a["id"] == ident), None)
        if asset is None: return
        self.progressbar.stop(); self.progressbar.configure(mode="determinate")
        self.progress.set(percent)
        self.cancel_button.configure(state="normal")
        self._show_job_controls(running=True)
        others = f" · 외 {len(self.video_pending) - 1}개 처리 중" if len(self.video_pending) > 1 else ""
        self.status.set(f"영상 가져오기 {percent}% · {stage} · {Path(asset['path']).name}{others}")

    def place_video(self, asset_id, frame):
        if not self._editable(): return
        asset = next((a for a in self.project["video_assets"] if a["id"] == asset_id), None)
        if not asset or asset_id not in self.video_cache:
            self.status.set("영상 준비가 끝난 뒤 배치하세요."); return
        self._commit_text_draft(); self._change()
        clip = core.video_defaults(asset_id, max(0, int(frame)), asset["frames"], core.project_size(self.project))
        clip["order"] = core.next_visual_order(self.project)
        self.project["videos"].append(clip)
        self.selection = ("video", clip["id"]); self._refresh()

    def append_all_videos(self):
        if not self._editable(): return
        placed = {c["asset"] for c in self.project["videos"]}
        assets = [a for a in self.project["video_assets"] if a["id"] not in placed]
        if not assets: self.status.set("이어 붙일 영상이 없습니다."); return
        if any(a["id"] not in self.video_cache for a in assets):
            self.status.set("모든 영상 준비가 끝난 뒤 이어 붙이세요."); return
        self._commit_text_draft(); self._change()
        start = max((c["end"] for c in core.visual_clips(self.project)), default=0)
        for asset in assets:
            clip = core.video_defaults(asset["id"], start, asset["frames"], core.project_size(self.project))
            clip["order"] = core.next_visual_order(self.project)
            self.project["videos"].append(clip); start = clip["end"]
        self.selection = ("video", clip["id"]); self._refresh()

    def _dispose_videos(self):
        self.video_cancel.set(); self.preview_cancel.set()
        self.audio_cancel.set()
        for cancel in self.media_job_cancels.values(): cancel.set()
        self.media_job_cancels.clear()
        # The single import queue reaches this barrier after all cancelled jobs.
        owner = self.cache_owner
        readers = (self.preview_thread, self.play_thread)
        def retire():
            if any(reader and reader.is_alive() for reader in readers):
                self.events.put(("retire_cache", owner, readers))
            else:
                disk_cache.release_project(owner)
        self.media_executor.submit(retire)
        self.cache_owner = object()
        self.audio_pending.clear(); self.audio_generation_by_id.clear()
        self.layer_cache = core.LayerCache(16*1024*1024)
        self.video_generation_by_id.clear()
        self.video_pending.clear()
        self.video_progress.clear()
        self.video_cache.clear()
        self.preview_thread = None
        self.preview_requests = queue.Queue(maxsize=1)
        self.preview_cancel = threading.Event()
        self.preview_requested = None; self.video_preview_key = None; self.video_preview_picture = None

    def _request_video_preview(self, key, frame):
        if self.exporting: return
        if key == self.preview_requested: return
        assets = []
        for asset in self.project["video_assets"]:
            cache = self.video_cache.get(asset["id"])
            if cache: assets.append(dict(asset, **cache))
        if any(c["asset"] not in self.video_cache for c in core.active_visuals(self.project, frame)
               if "source_in_frame" in c): return
        if not self.preview_thread or not self.preview_thread.is_alive():
            ffmpeg = self.tool("ffmpeg")
            cancel, requests = self.preview_cancel, self.preview_requests
            def worker():
                provider = None; signature = None
                cache = core.LayerCache(16*1024*1024)
                try:
                    while not cancel.is_set():
                        try: request_key, snapshot, number, prepared = requests.get(timeout=.5)
                        except queue.Empty:
                            if provider: provider.suspend()
                            continue
                        new_signature = tuple((a["id"], a["path"], a["proxy"]) for a in prepared)
                        if new_signature != signature:
                            if provider: provider.close()
                            provider = video_media.VideoFrameProvider(prepared, ffmpeg, cancel, preview=True)
                            signature = new_signature
                        try:
                            picture = core.render_scene(snapshot, number, video_frames=provider, cache=cache)
                            self.events.put(("video_preview", request_key, picture))
                        except Exception as e:
                            runtime.log_failure("preview", e)
                            if not cancel.is_set(): self.events.put(("video_preview_error", request_key, str(e)))
                finally:
                    if provider: provider.close()
            self.preview_thread = threading.Thread(target=worker, daemon=True); self.preview_thread.start()
        self.preview_requested = key
        try: self.preview_requests.get_nowait()
        except queue.Empty: pass
        self.preview_requests.put_nowait((key, copy.deepcopy(self.project), frame, assets))

    def cancel_job(self):
        if not self.exporting:
            self.video_cancel.set()
            for cancel in self.media_job_cancels.values(): cancel.set()
        super().cancel_job()

    def choose_audio(self):
        if not self._editable(): return
        paths = filedialog.askopenfilenames(filetypes=[("음악", "*.flac *.wav *.mp3")])
        if not paths: return
        self._commit_text_draft()
        known = {str(Path(a["path"]).resolve()).casefold() for a in self.project["audio_assets"]}
        added = []
        for path in paths:
            if str(Path(path).resolve()).casefold() in known: continue
            if Path(path).suffix.lower() not in core.AUDIO_EXTS or not Path(path).is_file():
                messagebox.showerror("음원 오류", "FLAC/WAV/MP3 파일을 선택하세요."); continue
            added.append({"id": core.uid(), "path": path, "samples": 0})
            known.add(str(Path(path).resolve()).casefold())
        if not added: return
        self._change(); self.project["audio_assets"].extend(added)
        for asset in added:
            self._analyze_asset(asset, auto_place=asset is self.project["audio_assets"][0])
        self._refresh()

    def _analyze_asset(self, asset, *, auto_place=False):
        if asset["id"] in self.audio_pending: return
        try: ffmpeg, ffprobe = self.tool("ffmpeg"), self.tool("ffprobe")
        except core.EditorError as e: messagebox.showerror("음원 오류", str(e)); return
        if self.audio_cancel.is_set(): self.audio_cancel = threading.Event()
        self.audio_token += 1
        token = self.audio_token
        self.audio_generation_by_id[asset["id"]] = token
        self.audio_pending[asset["id"]] = token
        cancel = threading.Event()
        self.media_job_cancels[("audio", asset["id"])] = cancel
        self.cancel_button.configure(state="normal")
        self.progressbar.configure(mode="indeterminate"); self.progressbar.start(12)
        self._show_job_controls(running=True)
        self.status.set("음원을 분석하는 중… " + Path(asset["path"]).name)
        if self.video_pending: self._update_video_import_display()
        def worker():
            try:
                if cancel.is_set() or self.audio_generation_by_id.get(asset["id"]) != token:
                    raise core.EditorError("음악 분석을 취소했습니다.")
                duration = core.probe_audio(asset["path"], ffprobe, cancel)
                pcm, bins, samples = core.analyze_audio_asset(asset["path"], ffmpeg, cancel, duration=duration)
                self.events.put(("audio_ready_v2", asset["id"], token, pcm, bins, samples, auto_place))
            except Exception as e:
                runtime.log_failure("audio_import", e)
                self.events.put(("audio_cancel_v2" if cancel.is_set() else "audio_error_v2",
                                 asset["id"], token, str(e)))
        self.media_executor.submit(disk_cache.run_import, self.cache_owner, worker)

    def _audio_metadata(self, asset, samples):
        ident = asset["id"]
        if any(c["asset"] == ident and c["source_out"] > samples for c in self.project["audio_clips"]):
            self.audio_cache.pop(ident, None)
            self.status.set("음원이 사용 구간보다 짧습니다. 기존 편집 구간을 유지했습니다. 원본을 다시 연결하세요.")
            return False
        asset["samples"] = samples
        return True

    def _recheck_audio(self):
        for asset in self.project["audio_assets"]:
            cached = self.audio_cache.get(asset["id"])
            if cached and cached.get("path", asset["path"]) == asset["path"]:
                self._audio_metadata(asset, cached["samples"])
            else:
                self.audio_cache.pop(asset["id"], None)
                self._analyze_asset(asset)

    def add_assets(self):
        if not self._editable(): return
        paths = filedialog.askopenfilenames(filetypes=[("이미지", "*.jpg *.jpeg *.png")])
        if not paths: return
        valid = []
        from PIL import Image
        for path in paths:
            try:
                with Image.open(path) as image: image.verify()
                valid.append(path)
            except Exception: messagebox.showwarning("이미지 제외", "읽을 수 없는 이미지: " + path)
        known = {str(Path(a["path"]).resolve()).casefold() for a in self.project["assets"]}
        fresh = [p for p in valid if str(Path(p).resolve()).casefold() not in known]
        if not fresh: return
        self._change()
        self.project["assets"].extend({"id": core.uid(), "path": p} for p in fresh)
        self.status.set(f"이미지 {len(fresh)}개를 등록했습니다.")
        self._refresh()

    def _library_down(self, ident):
        self._commit_text_draft()
        self.library_canvas.focus_set()
        self.selection = None
        self.library_selection = ident
        kind = ("audio" if any(a["id"] == ident for a in self.project["audio_assets"]) else
                "video" if any(a["id"] == ident for a in self.project["video_assets"]) else "image")
        self._library_start(kind, ident, None)
        self._refresh_library()
        self._show_properties()
        self.render_preview()
        self.draw_timeline()

    def _library_context(self, ident, event):
        self._library_down(ident)
        self.library_drag = None
        try: self.media_menu.tk_popup(event.x_root, event.y_root)
        finally: self.media_menu.grab_release()

    def delete_media(self):
        if not self._editable(): return
        self._commit_text_draft()
        for kind, asset_key, clip_key in (("audio", "audio_assets", "audio_clips"),
                                         ("image", "assets", "images"),
                                         ("video", "video_assets", "videos")):
            asset = next((a for a in self.project[asset_key] if a["id"] == self.library_selection), None)
            if asset is None: continue
            self._stop_audio()
            self._change()
            self.project[asset_key].remove(asset)
            cancel = self.media_job_cancels.pop((kind, asset["id"]), None)
            if cancel: cancel.set()
            clips = self.project[clip_key]
            removed = sum(c["asset"] == asset["id"] for c in clips)
            clips[:] = [c for c in clips if c["asset"] != asset["id"]]
            if kind == "audio":
                self.audio_cache.pop(asset["id"], None)
                self.audio_pending.pop(asset["id"], None)
                self.audio_generation_by_id.pop(asset["id"], None)
            elif kind == "video":
                self.video_cache.pop(asset["id"], None)
                self.video_pending.pop(asset["id"], None)
                self.video_generation_by_id.pop(asset["id"], None)
                self.video_progress.pop(asset["id"], None)
            self.library_selection = None
            self.library_drag = None
            if self.selection and self._selected() is None: self.selection = None
            self._refresh()
            if self.audio_pending or self.video_pending:
                self._update_audio_import_display()
            else:
                self.progressbar.stop()
                self.cancel_button.configure(state="disabled")
                self._show_job_controls()
            self.status.set(f"{Path(asset['path']).name} · 미디어와 클립 {removed}개 삭제. Ctrl+Z로 복원할 수 있습니다.")
            return
        self.status.set("미디어 목록에서 삭제할 파일을 선택하세요.")

    def _library_start(self, kind, ident, event):
        self._commit_text_draft()
        self._stop_audio()
        self.library_drag = {"kind": kind, "id": ident,
                             "x": event.x_root if event else self.root.winfo_pointerx(),
                             "y": event.y_root if event else self.root.winfo_pointery(),
                             "active": False, "valid": False}

    def _library_motion_anywhere(self, event):
        drag = self.library_drag
        if not drag: return
        dx = event.x_root - drag["x"]; dy = event.y_root - drag["y"]
        if not drag["active"] and max(abs(dx), abs(dy)) < 4: return
        drag["active"] = True
        t = self.timeline
        x = event.x_root - t.winfo_rootx(); y = event.y_root - t.winfo_rooty()
        if 0 <= x < t.winfo_width() and 0 <= y < t.winfo_height():
            if x < 30: t.xview_scroll(-1,"units")
            elif x > t.winfo_width()-30: t.xview_scroll(1,"units")
            if y < 30: t.yview_scroll(-1,"units")
            elif y > t.winfo_height()-30: t.yview_scroll(1,"units")
            drag["frame"] = self._x_to_frame(t.canvasx(x))
            drag["valid"] = self._track_at(t.canvasy(y)) == ("image" if drag["kind"] == "video" else drag["kind"]) and (
                drag["kind"] in ("audio", "video") or self.duration > 0)
            frame = drag["frame"]
            if drag["kind"] == "audio":
                asset = next((a for a in self.project["audio_assets"] if a["id"] == drag["id"]), None)
                if asset and drag["id"] in self.audio_cache:
                    drag["trial"] = {"start_sample": round(frame*core.RATE/core.FPS),
                                     "source_in": 0, "source_out": asset["samples"]}
                    drag["valid"] = drag["valid"] and core.valid_audio(self.project, drag["trial"])
                else: drag["valid"] = False
            elif drag["kind"] == "video":
                asset = next((a for a in self.project["video_assets"] if a["id"] == drag["id"]), None)
                if asset and drag["id"] in self.video_cache:
                    drag["trial"] = core.video_defaults(asset["id"], frame, asset["frames"], core.project_size(self.project))
                else: drag["valid"] = False
            elif drag["kind"] == "image":
                drag["trial"] = {"start": frame, "end": min(core.total_frames(self.duration),
                                                             frame+150)}
                drag["valid"] = drag["valid"] and drag["trial"]["end"] > frame
            else:
                drag["trial"] = {"start":frame,"end":min(core.total_frames(self.duration),frame+90)}
                drag["valid"] = drag["valid"] and drag["trial"]["end"]>frame
        else: drag["valid"] = False
        if drag["active"]:
            self.status.set("놓을 수 있는 위치입니다." if drag["valid"] else
                            "해당 종류의 트랙에 놓으세요. 음원은 분석 완료 후 배치할 수 있습니다.")
            self._queue_drag_scroll()
        self.draw_timeline()

    def _library_drop_anywhere(self, event):
        drag = self.library_drag
        self.library_drag = None
        self._cancel_drag_scroll()
        if not drag or not drag["active"] or not drag["valid"]: self.draw_timeline(); return
        frame = drag["frame"]
        if drag["kind"] == "image": self.place_asset(drag["id"], frame)
        elif drag["kind"] == "video": self.place_video(drag["id"], frame)
        elif drag["kind"] == "audio": self.place_audio(drag["id"], frame)
        else: self.add_text(frame)

    def add_selected_asset(self):
        if any(a["id"] == self.library_selection for a in self.project["audio_assets"]):
            self.place_audio(self.library_selection, round(self.position*core.FPS)); return
        if any(a["id"] == self.library_selection for a in self.project["video_assets"]):
            if self.library_selection not in self.video_cache:
                asset = next(a for a in self.project["video_assets"] if a["id"] == self.library_selection)
                self._prepare_video(asset); return
            self.place_video(self.library_selection, round(self.position*core.FPS)); return
        if self.library_selection and self.duration:
            self.place_asset(self.library_selection, round(self.position * core.FPS))

    def place_asset(self, asset_id, frame):
        if not self._editable() or not self.duration: return
        start = max(0, int(frame)); end = min(core.total_frames(self.duration), start + 5 * core.FPS)
        if end <= start: return
        self._commit_text_draft(); self._change()
        clip = core.image_defaults(asset_id, start, end, core.project_size(self.project))
        clip["order"] = core.next_visual_order(self.project)
        self.project["images"].append(clip)
        self.selection = ("image", clip["id"]); self.seek(start / core.FPS); self._refresh()

    def place_audio(self, asset_id, frame):
        if not self._editable(): return
        asset = next((a for a in self.project["audio_assets"] if a["id"] == asset_id), None)
        if not asset or asset_id not in self.audio_cache:
            self.status.set("음원 분석이 끝난 뒤 배치할 수 있습니다."); return
        clip = core.audio_defaults(asset_id, max(0, int(frame * core.RATE / core.FPS)), asset["samples"])
        if not core.valid_audio(self.project, clip): return
        self._commit_text_draft(); self._change()
        self.project["audio_clips"].append(clip)
        self.selection = ("audio", clip["id"]); self._refresh()

    def append_all_audio(self):
        if not self._editable() or not self.project["audio_assets"]: return
        placed = {c["asset"] for c in self.project["audio_clips"]}
        assets = [a for a in self.project["audio_assets"] if a["id"] not in placed]
        if not assets:
            self.status.set("모든 음악이 이미 타임라인에 배치되어 있습니다."); return
        if any(a["id"] not in self.audio_cache for a in assets):
            self.status.set("모든 음원 분석이 끝난 뒤 이어 붙일 수 있습니다."); return
        self._commit_text_draft(); self._change()
        start = max((core.audio_end(c) for c in self.project["audio_clips"]), default=0)
        for asset in assets:
            clip = core.audio_defaults(asset["id"], start, asset["samples"])
            self.project["audio_clips"].append(clip)
            start = core.audio_end(clip)
        self.selection = ("audio", clip["id"])
        self._refresh()
        self.status.set(f"음악 {len(assets)}개를 타임라인 끝에 이어 붙였습니다.")

    def append_all_images(self):
        if not self._editable() or not self.project["assets"]: return
        start = max((c["end"] for c in self.project["images"]), default=0)
        end = core.total_frames(self.duration)
        placed = {c["asset"] for c in self.project["images"]}
        assets = [a for a in self.project["assets"] if a["id"] not in placed]
        if not assets:
            self.status.set("모든 이미지가 이미 타임라인에 배치되어 있습니다."); return
        if end - start < len(assets):
            self.status.set("이미지를 이어 붙일 시간이 부족합니다. 음악을 추가하거나 이미지 구간을 줄이세요."); return
        self._commit_text_draft(); self._change()
        for index, asset in enumerate(assets):
            begin = start + (end - start) * index // len(assets)
            finish = start + (end - start) * (index + 1) // len(assets)
            clip = core.image_defaults(asset["id"], begin, finish, core.project_size(self.project))
            clip["order"] = core.next_visual_order(self.project)
            self.project["images"].append(clip)
        self.selection = ("image", clip["id"])
        self._refresh()
        self.status.set(f"이미지 {len(assets)}개를 남은 영상 구간에 같은 길이로 이어 붙였습니다.")

    def add_text(self, frame=None):
        if not self._editable() or not self.duration: return
        self._commit_text_draft()
        start = max(0, round(self.position * core.FPS) if frame is None else int(frame))
        end = min(core.total_frames(self.duration), start + 3 * core.FPS)
        if end <= start: return
        self._change()
        width, height = core.project_size(self.project)
        item = {"id": core.uid(), "start": start, "end": end, "text": "텍스트",
                "x": width//2, "y": round(height*7/9), "width": round(width*5/8), "size": 64, "font": "malgun.ttf",
                "color": "#ffffff", "background": "#000000", "background_alpha": 160,
                "outline": 2, "align": "center",
                "order": max((t.get("order", 0) for t in self.project["texts"]), default=0) + 1}
        self.project["texts"].append(item); self.selection = ("text", item["id"]); self._refresh()

    def delete_selected(self):
        if self.root.focus_get() == self.library_canvas:
            self.delete_media(); return
        self._commit_text_draft()
        item = self._selected()
        if not item or not self._editable(): return
        collection = {"audio": self.project["audio_clips"], "image": self.project["images"],
                      "video": self.project["videos"],
                      "text": self.project["texts"]}[self.selection[0]]
        self._change(); collection.remove(item); self.selection = None; self._refresh()

    def split_selected(self):
        self._commit_text_draft()
        item = self._selected()
        if item is None or not self._editable():
            self.status.set("분할할 클립을 선택하세요."); return
        kind = self.selection[0]
        try:
            left, right = core.split_clip(self.project, kind, item, round(self.position*core.FPS))
        except core.EditorError as error:
            self.status.set(str(error)); return
        collection = self.project[{"audio":"audio_clips", "image":"images", "video":"videos", "text":"texts"}[kind]]
        self._stop_audio(); self._change()
        index = collection.index(item)
        collection[index:index+1] = [left, right]
        self.selection = (kind, right["id"])
        self._refresh(); self.timeline.focus_set()
        self.status.set("클립을 분할했습니다. 오른쪽 조각을 선택했습니다. Ctrl+Z로 되돌릴 수 있습니다.")

    def close_gap(self):
        if not self._editable(): return
        self._commit_text_draft()
        gap = core.empty_gap_at(self.project, round(self.position*core.FPS))
        if gap is None:
            self.status.set("음악·화면·문구가 모두 비어 있는 구간에 재생 헤드를 놓으세요."); return
        begin, end = gap
        self._stop_audio(); self._change()
        for item in self.project["audio_clips"]:
            if item["start_sample"] >= end*(core.RATE//core.FPS):
                item["start_sample"] -= (end-begin)*(core.RATE//core.FPS)
        for item in core.visual_clips(self.project) + self.project["texts"]:
            if item["start"] >= end:
                item["start"] -= end-begin; item["end"] -= end-begin
        self.position = begin/core.FPS
        self._refresh()
        self.status.set(f"전체 빈 구간 {(end-begin)/core.FPS:.3f}초를 닫았습니다. 뒤쪽 클립을 함께 이동했습니다.")

    def copy_selected(self):
        self._commit_text_draft()
        item = self._selected()
        if item is None:
            self.status.set("타임라인에서 복사할 클립을 선택하세요."); return
        self.clipboard_clip = (self.selection[0], copy.deepcopy(item))
        self.status.set("클립을 복사했습니다. 재생 위치를 정한 뒤 Ctrl+V로 붙여넣으세요.")

    def paste_clip(self):
        if not self._editable(): return
        if self.clipboard_clip is None:
            self.status.set("먼저 타임라인 클립을 복사하세요."); return
        self._commit_text_draft()
        kind, original = self.clipboard_clip
        if kind != "text":
            asset_key = {"audio": "audio_assets", "image": "assets", "video": "video_assets"}[kind]
            asset = next((a for a in self.project[asset_key] if a["id"] == original["asset"]), None)
            if asset is None:
                self.status.set("복사한 클립의 원본 미디어가 프로젝트에 없습니다."); return
        trial = copy.deepcopy(original)
        trial["id"] = core.uid()
        collection = self.project[{"audio": "audio_clips", "image": "images", "video": "videos", "text": "texts"}[kind]]
        if kind == "audio":
            trial["start_sample"] = max(0, round(self.position*core.RATE))
            valid = core.valid_audio(self.project, trial) and trial["source_out"] <= asset.get("samples", 0)
        else:
            trial["start"] = max(0, round(self.position*core.FPS))
            trial["end"] = trial["start"] + original["end"] - original["start"]
            trial["order"] = (max((t.get("order", 0) for t in collection), default=0)+1
                              if kind == "text" else core.next_visual_order(self.project))
            valid = core.valid_video(self.project, trial) if kind == "video" else True
        if not valid:
            self.status.set("복사한 클립의 원본 구간을 확인하세요."); return
        self._stop_audio()
        self._change()
        collection.append(trial)
        self.selection = (kind, trial["id"])
        self._refresh()
        self.timeline.focus_set()
        self.status.set("재생 위치에 클립을 붙여넣었습니다.")

    def duplicate_selected(self):
        self._commit_text_draft()
        item = self._selected()
        if not item or not self._editable(): return
        kind = self.selection[0]
        trial = copy.deepcopy(item); trial["id"] = core.uid()
        if kind == "audio":
            trial["start_sample"] = core.audio_end(item)
            valid = core.valid_audio(self.project, trial)
            collection = self.project["audio_clips"]
        else:
            duration = item["end"] - item["start"]
            trial["start"] = item["end"]; trial["end"] = item["end"] + duration
            collection = {"image": self.project["images"], "video": self.project["videos"], "text": self.project["texts"]}[kind]
            if kind in ("image", "video"): trial["order"] = core.next_visual_order(self.project)
            valid = trial["start"] >= 0 and trial["end"] > trial["start"]
            if kind == "text": trial["order"] = max((t.get("order",0) for t in collection), default=0)+1
        if not valid:
            self.status.set("복제할 빈 구간이 없습니다."); return
        self._change(); collection.append(trial); self.selection = (kind, trial["id"]); self._refresh()

    def undo_action(self):
        self._commit_text_draft()
        if not self.undo or not self._editable(): return
        self.redo.append(copy.deepcopy(self.project)); self.project = self.undo.pop()
        self.dirty = True; self.selection = None; self.revision += 1; self._recheck_videos(); self._recheck_audio(); self._refresh()

    def redo_action(self):
        self._commit_text_draft()
        if not self.redo or not self._editable(): return
        self.undo.append(copy.deepcopy(self.project)); self.project = self.redo.pop()
        self.dirty = True; self.selection = None; self.revision += 1; self._recheck_videos(); self._recheck_audio(); self._refresh()





    def show_composition(self):
        if self.composition_dialog and self.composition_dialog.winfo_exists():
            self.composition_dialog.lift(); self._refresh_composition(); return
        dialog=tk.Toplevel(self.root)
        dialog.title("전체 구성")
        dialog.geometry("780x480")
        dialog.configure(bg=UI_COLORS["surface"])
        dialog.transient(self.root)
        self.composition_dialog=dialog
        body=ttk.Frame(dialog, style="Panel.TFrame", padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="전체 구성", style="PanelTitle.TLabel").pack(anchor="w")
        self.composition_summary=ttk.Label(body, style="Muted.TLabel")
        self.composition_summary.pack(anchor="w", pady=(5, 10))
        table_wrap=ttk.Frame(body, style="Panel.TFrame")
        table_wrap.pack(fill="both", expand=True)
        columns=("kind","name","start","end","note")
        table=ttk.Treeview(table_wrap, columns=columns, show="headings", selectmode="browse")
        for key,title,width in (("kind","구분",75),("name","내용",270),("start","시작",100),
                                ("end","끝",100),("note","상태",150)):
            table.heading(key,text=title)
            table.column(key,width=width,stretch=key=="name")
        table.tag_configure("gap", foreground="#926300")
        table.tag_configure("outside", foreground="#B91C1C")
        scroll=ttk.Scrollbar(table_wrap, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=scroll.set)
        table.pack(side="left",fill="both",expand=True)
        scroll.pack(side="right",fill="y")
        self.composition_tree=table
        table.bind("<Double-1>", lambda e: self._jump_to_composition())
        table.bind("<Return>", lambda e: self._jump_to_composition())
        actions=ttk.Frame(body, style="Panel.TFrame")
        actions.pack(fill="x", pady=(10, 0))
        ttk.Button(actions, text="위치로 이동", command=self._jump_to_composition).pack(side="left")
        ttk.Button(actions, text="선택 복제", command=lambda: self._composition_edit("duplicate")).pack(side="left", padx=6)
        ttk.Button(actions, text="선택 삭제", style="Danger.TButton",
                   command=lambda: self._composition_edit("delete")).pack(side="left")
        ttk.Button(actions, text="전체 맞춤", command=self.fit_zoom).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", lambda: (dialog.destroy(), setattr(self,"composition_dialog",None)))
        self._refresh_composition()

    @staticmethod
    def _interval_gaps(intervals, limit):
        if limit<=0: return
        cursor=0
        for start,end in sorted(intervals):
            if start>cursor: yield cursor,min(start,limit)
            cursor=max(cursor,end)
            if cursor>=limit: break
        if cursor<limit: yield cursor,limit

    def _refresh_composition(self):
        table=self.composition_tree
        previous=table.selection()
        previous_item=self.composition_rows.get(previous[0]) if previous else None
        table.delete(*table.get_children())
        self.composition_rows={}
        duration=self.duration
        entries=[]
        assets={a["id"]:Path(a["path"]).name for a in self.project["assets"]}
        assets.update({a["id"]:Path(a["path"]).name for a in self.project["video_assets"]})
        audio_assets={a["id"]:Path(a["path"]).name for a in self.project["audio_assets"]}
        for kind,items in (("image",self.project["images"]),("video",self.project["videos"]),("text",self.project["texts"]),
                           ("audio",self.project["audio_clips"])):
            for item in items:
                if kind=="audio":
                    start,end=core.audio_start(item)/core.RATE,core.audio_end(item)/core.RATE
                    name=audio_assets.get(item["asset"],"누락된 음원")
                else:
                    start,end=item["start"]/core.FPS,item["end"]/core.FPS
                    name=assets.get(item["asset"],"누락된 미디어") if kind in ("image","video") else item["text"].replace("\n"," ")
                entries.append((start,0,kind,item["id"],name,end,
                                "영상 끝 초과" if end>duration+1e-6 else ""))
        image_gaps=list(self._interval_gaps(
            ((i["start"]/core.FPS,i["end"]/core.FPS) for i in core.visual_clips(self.project)),duration))
        audio_gaps=list(self._interval_gaps(
            ((core.audio_start(i)/core.RATE,core.audio_end(i)/core.RATE)
             for i in core.timeline_audio(self.project)),duration))
        for kind,gaps,label in (("image",image_gaps,"검은 화면"),("audio",audio_gaps,"무음")):
            for start,end in gaps:
                if end>start: entries.append((start,1,kind,None,label,end,"빈 구간"))
        names={"image":"이미지","video":"영상","text":"텍스트","audio":"음악"}
        for index,(start,_,kind,ident,name,end,note) in enumerate(sorted(entries)):
            row=f"row-{index}"
            table.insert("","end",iid=row,
                         values=(names[kind],name[:90],clock(start),clock(end),note),
                         tags=("gap",) if ident is None else ("outside",) if note else ())
            self.composition_rows[row]=(kind,ident,start)
        if previous_item:
            for row, item in self.composition_rows.items():
                if item[:2]==previous_item[:2] and (item[1] is not None or item[2]==previous_item[2]):
                    table.selection_set(row)
                    break
        self.composition_summary.configure(text=(
            f"영상 {clock(duration)}  ·  음악 {len(self.project['audio_clips'])}개  ·  "
            f"이미지 {len(self.project['images'])}개  ·  텍스트 {len(self.project['texts'])}개  ·  "
            f"영상 클립 {len(self.project['videos'])}개  ·  "
            f"검은 화면 {len(image_gaps)}곳  ·  무음 {len(audio_gaps)}곳"))

    def _jump_to_composition(self):
        selected=self.composition_tree.selection()
        if not selected: return
        kind,ident,start=self.composition_rows[selected[0]]
        self.selection=(kind,ident) if ident else None
        self.seek(start)
        self._show_properties(); self.draw_timeline()
        full=float(str(self.timeline.cget("scrollregion")).split()[2])
        self.timeline.xview_moveto(max(0,start*self.zoom-self.timeline.winfo_width()/3)/max(1,full))
        self.draw_timeline()

    def _composition_edit(self, action):
        selected=self.composition_tree.selection()
        if not selected: return
        kind,ident,_=self.composition_rows[selected[0]]
        if not ident: return
        self.selection=(kind,ident)
        if action=="duplicate": self.duplicate_selected()
        else: self.delete_selected()

    def _x_to_frame(self, x):
        return max(0, round(max(0, x) / self.zoom * core.FPS))

    def _track_at(self, y):
        if y < 24: return "seek"
        if y < self.image_y: return "text"
        if y < self.audio_y: return "image"
        if y < self.audio_y + self.audio_track_height: return "audio"
        return None

    @staticmethod
    def _media_lanes(items, start, end, stacked=False):
        lanes = []
        ordered = items if stacked else sorted(items, key=start)
        for item in ordered:
            first = 0
            if stacked:
                first = max((index + 1 for index, lane in enumerate(lanes)
                             if any(start(item) < end(other) and end(item) > start(other)
                                    for other in lane)), default=0)
            for lane in lanes[first:]:
                if all(end(other) <= start(item) or start(other) >= end(item)
                       for other in lane):
                    lane.append(item)
                    break
            else:
                lanes.append([item])
        return lanes or [[]]

    def draw_timeline(self):
        c = self.timeline
        if not c.winfo_exists(): return
        c.delete("all")
        lanes = self._text_lanes()
        rows = max(1, len(lanes))
        image_lanes = self._media_lanes(core.visual_clips(self.project),
                                        lambda clip: clip["start"], lambda clip: clip["end"], stacked=True)
        audio_lanes = self._media_lanes(self.project["audio_clips"], core.audio_start, core.audio_end)
        self.image_y = 24 + rows * 42
        self.audio_y = self.image_y + len(image_lanes) * 58
        height = max(c.winfo_height(), self.audio_y + len(audio_lanes) * 64)
        self.audio_track_height = height - self.audio_y
        self.audio_lane_height = self.audio_track_height / len(audio_lanes)
        latest = max([self.duration] + [i["end"] / core.FPS for i in core.visual_clips(self.project)]
                     + [t["end"] / core.FPS for t in self.project["texts"]])
        for drag in (self.drag,self.library_drag):
            if drag and drag.get("trial"):
                trial=drag["trial"]
                latest=max(latest,(core.audio_end(trial)/core.RATE if drag["kind"]=="audio"
                                   else trial["end"]/core.FPS))
        full_w = max(c.winfo_width(), 8 + (latest + 10) * self.zoom)
        c.configure(scrollregion=(0, 0, full_w, height))
        for y0,y1,color in ((0,24,UI_COLORS["ruler"]),(24,self.image_y,UI_COLORS["track_text"]),
                            (self.image_y,self.audio_y,UI_COLORS["track_image"]),
                            (self.audio_y,height,UI_COLORS["track_audio"])):
            c.create_rectangle(0,y0,full_w,y1,fill=color,outline="")
        if self.duration:
            c.create_rectangle(self.duration*self.zoom,24,full_w,height,
                               fill=UI_COLORS["outside"],outline="")
        for y in ([24] + [24+lane*42 for lane in range(1,rows)]
                  + [self.image_y+lane*58 for lane in range(len(image_lanes))]
                  + [self.audio_y+lane*self.audio_lane_height for lane in range(len(audio_lanes))]):
            c.create_line(0,y,full_w,y,fill=UI_COLORS["track_divider"])
        header=self.track_header
        header.delete("all"); header.configure(scrollregion=(0,0,self.track_header_width,height))
        header.create_rectangle(0,0,self.track_header_width,24,fill=UI_COLORS["ruler"],outline="")
        header.create_text(12,12,text="시간",anchor="w",fill=UI_COLORS["timeline_muted"],
                           font=("Malgun Gothic",8,"bold"))
        for lane,items in enumerate(lanes):
            y0=24+lane*42
            self._draw_track_header(y0,y0+42,UI_COLORS["text_clip_top"],
                                    f"텍스트 {lane+1}",len(items))
        for lane, items in enumerate(image_lanes):
            top=self.image_y+(len(image_lanes)-1-lane)*58
            self._draw_track_header(top,top+58,UI_COLORS["image_clip_top"],
                                    f"{'화면' if self.project['videos'] else '이미지'} {lane+1}",len(items))
        for lane, items in enumerate(audio_lanes):
            top=self.audio_y+lane*self.audio_lane_height
            self._draw_track_header(top,top+self.audio_lane_height,UI_COLORS["audio_clip_top"],
                                    f"음악 {lane+1}",len(items))
        header.create_line(self.track_header_width-1,0,self.track_header_width-1,height,
                           fill=UI_COLORS["track_divider"])
        self.track_header.yview_moveto(c.yview()[0])
        left,right = max(0,c.canvasx(0)),c.canvasx(c.winfo_width())
        for kind,intervals,y0,y1,label in (
            ("image",((i["start"]/core.FPS,i["end"]/core.FPS) for i in core.visual_clips(self.project)),
             self.image_y+6,self.image_y+52,"검은 화면"),
            ("audio",((core.audio_start(i)/core.RATE,core.audio_end(i)/core.RATE)
                      for i in core.timeline_audio(self.project)),self.audio_y+6,height-6,"무음")):
            for start,end in self._interval_gaps(intervals,self.duration):
                x0,x1=start*self.zoom,end*self.zoom
                if x1<left or x0>right: continue
                c.create_rectangle(x0,y0,x1,y1,
                                   fill=UI_COLORS["gap_image"] if kind=="image" else UI_COLORS["gap_audio"],
                                   outline="")
                c.create_line(x0,y0,x1,y0,fill=UI_COLORS["track_divider"],dash=(4,4))
                if x1-x0>70:
                    c.create_text(x0+6,(y0+y1)/2,text=label,anchor="w",
                                  fill="#92400E" if kind=="image" else UI_COLORS["timeline_muted"])
        step = next((s for s in (1,2,5,10,30,60,300,600) if s*self.zoom >= 70),1800)
        minor=step/4 if step*self.zoom/4>=16 else step/2
        sec=math.floor(left/self.zoom/minor)*minor
        while sec*self.zoom<=right+minor*self.zoom:
            if abs(sec/step-round(sec/step))>1e-6:
                x=sec*self.zoom
                c.create_line(x,18,x,23,fill=UI_COLORS["timeline_muted"])
            sec+=minor
        for sec in range(max(0,int(left/self.zoom/step)*step), int(right/self.zoom)+step,step):
            x = sec*self.zoom
            c.create_line(x,16,x,height,fill=UI_COLORS["grid"])
            c.create_text(x+5,9,text=clock(sec)[:5],anchor="w",fill=UI_COLORS["timeline_text"],
                          font=("Consolas",8))
        if self.duration:
            x = self.duration*self.zoom
            c.create_line(x,24,x,height,fill=UI_COLORS["error"],dash=(3,3))
            c.create_text(x+4,25,text="영상 끝",anchor="nw",fill=UI_COLORS["error"])
        for lane, items in enumerate(lanes):
            for item in items:
                self._draw_clip(item,"text",27+lane*42,34,UI_COLORS["text_clip"],item["text"].replace("\n"," "))
        for lane, items in enumerate(image_lanes):
            y=self.image_y+(len(image_lanes)-1-lane)*58
            for clip in items:
                if "source_in_frame" in clip:
                    asset = next((a for a in self.project["video_assets"] if a["id"] == clip["asset"]), None)
                    cache = self.video_cache.get(clip["asset"], {})
                    label = ("▷ " + Path(asset["path"]).name if asset else "누락된 영상")
                    label += " · 소리 켬" if clip.get("audio_enabled") else " · 소리 끔"
                    self._draw_clip(clip,"video",y+6,46,UI_COLORS["video_clip"],label,cache.get("thumbnail"))
                    continue
                asset = next((a for a in self.project["assets"] if a["id"] == clip["asset"]), None)
                name = Path(asset["path"]).name if asset else "누락"
                self._draw_clip(clip,"image",y+6,46,UI_COLORS["image_clip"],name,
                                asset["path"] if asset else None)
                effect,length,previous = core.transition_info(self.project,clip)
                if clip.get("transition",{}).get("type") != "cut":
                    x0 = self._frame_x(clip["start"])
                    x1 = self._frame_x(clip["start"] + min(clip["transition"]["frames"],clip["end"]-clip["start"]))
                    c.create_rectangle(x0,y+6,x1,y+19,
                                       fill="#a67832" if effect != "cut" else "#654b37",outline="",
                                       tags=("transition",clip["id"]))
                    if x1-x0 > 26:
                        c.create_text(x0+3,y+12,text=clip["transition"]["type"],
                                      anchor="w",fill="white",tags=("transition",clip["id"]))
        for lane, items in enumerate(audio_lanes):
            y=self.audio_y+lane*self.audio_lane_height
            for clip in items:
                asset = next((a for a in self.project["audio_assets"] if a["id"] == clip["asset"]), None)
                label = Path(asset["path"]).name if asset else "누락"
                self._draw_clip(clip,"audio",y+6,self.audio_lane_height-12,UI_COLORS["audio_clip"],label)
                cache = self.audio_cache.get(clip["asset"])
                if cache:
                    bins = cache["bins"]
                    x0 = core.audio_start(clip)/core.RATE*self.zoom
                    x1 = core.audio_end(clip)/core.RATE*self.zoom
                    center = y+self.audio_lane_height/2+8
                    amplitude = min(40,max(15,(self.audio_lane_height-44)/2))
                    for px in range(max(int(left),int(x0)+8), min(int(right),int(x1)-8), 2):
                        source_s = clip["source_in"]/core.RATE+(px-x0)/self.zoom
                        idx = int(source_s*core.RATE/core.waveform_stride(cache["samples"]))
                        if 0 <= idx < len(bins):
                            peak = min(1,bins[idx])
                            c.create_line(px,center-peak*amplitude,px,center+peak*amplitude,
                                          fill=UI_COLORS["waveform"],tags=("audio",clip["id"]))
        drag = self.drag or self.library_drag
        if drag and drag.get("active") and drag.get("trial"):
            trial = drag["trial"]; kind = drag["kind"]
            if kind == "audio": a,b = core.audio_start(trial)/core.RATE,core.audio_end(trial)/core.RATE
            else: a,b = trial["start"]/core.FPS,trial["end"]/core.FPS
            y = {"text":30,"image":self.image_y+9,"video":self.image_y+9,"audio":self.audio_y+9}[kind]
            track_top,track_bottom={"text":(24,self.image_y),"image":(self.image_y,self.audio_y),
                                    "video":(self.image_y,self.audio_y),"audio":(self.audio_y,height)}[kind]
            c.create_rectangle(left,track_top,right,track_bottom,outline=UI_COLORS["success"] if drag.get("valid") else UI_COLORS["error"],
                               width=2)
            c.create_rectangle(a*self.zoom,y,b*self.zoom,y+28,fill="#4a9970" if drag.get("valid") else "#a24141",
                               stipple="gray25",outline="white",width=2)
            c.create_text(a*self.zoom+4,y-4,text=f"{clock(a)} – {clock(b)}  ({clock(b-a)})",
                          anchor="sw",fill="white")
        x=self._frame_x(round(self.position*core.FPS))
        self.playhead_height=height
        self.playhead_line=c.create_line(x,16,x,height,fill=UI_COLORS["playhead"],width=2,tags=("playhead",))
        self.playhead_marker=c.create_polygon(x-6,16,x+6,16,x,27,fill=UI_COLORS["playhead"],tags=("playhead",))

    def _draw_track_header(self, top, bottom, accent, label, count):
        c=self.track_header
        middle=(top+bottom)/2
        c.create_rectangle(0,top,self.track_header_width,bottom,
                           fill=UI_COLORS["track_header"],outline="")
        c.create_rectangle(0,top+8,3,bottom-8,fill=accent,outline="")
        c.create_text(12,middle-8,text=label,anchor="w",fill=UI_COLORS["timeline_text"],
                      font=("Malgun Gothic",9,"bold"))
        c.create_text(12,middle+9,text=f"{count}개 클립",anchor="w",fill=UI_COLORS["timeline_muted"],
                      font=("Malgun Gothic",8))
        c.create_line(0,bottom,self.track_header_width,bottom,fill=UI_COLORS["track_divider"])

    def _timeline_hover(self,event):
        if self.drag or self.library_drag: return
        c=self.timeline; x=c.canvasx(event.x); y=c.canvasy(event.y)
        cursor="crosshair"
        for ident in reversed(c.find_overlapping(x-1,y-1,x+1,y+1)):
            tags=c.gettags(ident)
            if tags and tags[0] in ("image","video","audio","text") and len(tags)>1:
                kind,clip_id=tags[:2]
                items={"image":self.project["images"],"audio":self.project["audio_clips"],
                       "video":self.project["videos"],"text":self.project["texts"]}[kind]
                clip=next((item for item in items if item["id"]==clip_id),None)
                if clip:
                    if kind=="audio": left,right=core.audio_start(clip)/core.RATE*self.zoom,core.audio_end(clip)/core.RATE*self.zoom
                    else: left,right=self._frame_x(clip["start"]),self._frame_x(clip["end"])
                    cursor="sb_h_double_arrow" if min(abs(x-left),abs(x-right))<=8 else "fleur"
                break
        if str(c.cget("cursor"))!=cursor: c.configure(cursor=cursor)

    def _draw_clip(self, item, kind, y, h, color, label, thumbnail=None):
        c = self.timeline
        if kind == "audio": start,end=core.audio_start(item)/core.RATE,core.audio_end(item)/core.RATE
        else: start,end=item["start"]/core.FPS,item["end"]/core.FPS
        x0,x1=start*self.zoom,end*self.zoom
        if x1 < c.canvasx(0) or x0 > c.canvasx(c.winfo_width()): return
        visible_left=max(x0,c.canvasx(0))
        selected = self.selection == (kind,item["id"])
        rounded_clip(c,x0,y,x1,y+h,fill=color,
                           outline=UI_COLORS["primary"] if selected else UI_COLORS["clip_border"],
                           width=2 if selected else 1,
                           tags=(kind,item["id"]))
        label_x=visible_left+10
        if thumbnail and x1-visible_left > 110:
            try:
                path=Path(thumbnail)
                key=(str(path),path.stat().st_mtime_ns,"timeline-v2")
                photo=self.timeline_thumbnail_cache.get(key)
                if photo is None:
                    frame_image=core.thumbnail_image(path,(42,30),"RGB")
                    photo=ImageTk.PhotoImage(frame_image,master=self.root)
                    if len(self.timeline_thumbnail_cache)>180: self.timeline_thumbnail_cache.clear()
                    self.timeline_thumbnail_cache[key]=photo
                c.create_image(visible_left+8,y+h/2,anchor="w",image=photo,tags=(kind,item["id"]))
                label_x=visible_left+56
            except (OSError,ValueError,core.EditorError):
                pass
        if selected and x1-x0 > 18:
            middle=y+h/2
            for handle_x in (x0+5,x1-5):
                c.create_line(handle_x,middle-10,handle_x,middle+10,
                              fill=UI_COLORS["primary"],width=2,tags=(kind,item["id"]))
        if x1-label_x > 26:
            chars=max(1,int((x1-label_x-8)/7))
            c.create_text(label_x,y+10 if kind=="audio" else y+h/2,
                          text=label[:chars-1]+"…" if len(label)>chars else label,
                          anchor="nw" if kind=="audio" else "w",fill=UI_COLORS["timeline_text"],
                          font=("Malgun Gothic",9),tags=(kind,item["id"]))

    def _snap_frame(self, value, kind, ident, alt=False):
        value=max(0,int(value))
        if not self.snap.get() or alt: return value
        points=[0,round(self.position*core.FPS),round(self.duration*core.FPS)]
        for clip in core.visual_clips(self.project)+self.project["texts"]:
            if clip["id"] != ident: points.extend((clip["start"],clip["end"]))
        for clip in self.project["audio_clips"]:
            if clip["id"] != ident:
                points.extend((round(core.audio_start(clip)*core.FPS/core.RATE),
                               round(core.audio_end(clip)*core.FPS/core.RATE)))
        closest=min(points,key=lambda p:abs(p-value))
        return closest if abs(closest-value)*self.zoom/core.FPS <= 8 else value

    def _snap_move_start(self, start, length, kind, ident, alt):
        snapped_start=self._snap_frame(start,kind,ident,alt)
        snapped_end=self._snap_frame(start+length,kind,ident,alt)-length
        candidates=[candidate for candidate in (snapped_start,snapped_end) if candidate!=start]
        return min(candidates,key=lambda candidate:abs(candidate-start)) if candidates else start

    def _queue_drag_scroll(self):
        if self._drag_scroll_job is None and (self.drag or self.library_drag):
            self._drag_scroll_job=self.root.after(60,self._drag_scroll_tick)

    def _cancel_drag_scroll(self):
        if self._drag_scroll_job is not None:
            self.root.after_cancel(self._drag_scroll_job)
            self._drag_scroll_job=None

    def _drag_scroll_tick(self):
        self._drag_scroll_job=None
        if not (self.drag or self.library_drag): return
        c=self.timeline
        x=self.root.winfo_pointerx()-c.winfo_rootx()
        y=self.root.winfo_pointery()-c.winfo_rooty()
        if not (0<=x<c.winfo_width() and 0<=y<c.winfo_height()): return
        near=x<30 or x>c.winfo_width()-30 or y<30 or y>c.winfo_height()-30
        if not near: return
        if self.library_drag:
            self._library_motion_anywhere(SimpleNamespace(x_root=self.root.winfo_pointerx(),
                                                          y_root=self.root.winfo_pointery()))
        elif self.drag and self.drag["kind"]!="seek":
            if x<30: c.xview_scroll(-1,"units")
            elif x>c.winfo_width()-30: c.xview_scroll(1,"units")
            if y<30: c.yview_scroll(-1,"units")
            elif y>c.winfo_height()-30: c.yview_scroll(1,"units")
            self._timeline_move(SimpleNamespace(x=x,y=y,state=self.drag.get("state",0)),from_scroll=True)
        self._queue_drag_scroll()

    def _timeline_context(self, event):
        self._timeline_down(event)
        self.drag = None
        self._cancel_drag_scroll()
        self.draw_timeline()
        self.timeline_menu.entryconfigure(0, state="normal" if self._selected() else "disabled")
        self.timeline_menu.entryconfigure(1, state="normal" if self.clipboard_clip and not self.exporting else "disabled")
        try: self.timeline_menu.tk_popup(event.x_root, event.y_root)
        finally: self.timeline_menu.grab_release()

    def _timeline_down(self,event):
        self._commit_text_draft(); self.timeline.focus_set()
        c=self.timeline; x=c.canvasx(event.x); y=c.canvasy(event.y)
        hits=c.find_overlapping(x-1,y-1,x+1,y+1)
        chosen=None
        for ident in reversed(hits):
            tags=c.gettags(ident)
            if tags and tags[0] in ("image","video","audio","text","transition") and len(tags)>1:
                chosen=(tags[0],tags[1]); break
        if chosen and self._editable():
            kind, ident=chosen
            if kind == "transition": kind="image"
            self.selection=(kind,ident)
            item=self._selected()
            if kind == "audio": start,end=core.audio_start(item)/core.RATE,core.audio_end(item)/core.RATE
            else: start,end=item["start"]/core.FPS,item["end"]/core.FPS
            left,right=start*self.zoom,end*self.zoom
            width=right-left
            edge="body"
            if chosen[0] == "transition": edge="transition"
            elif event.state & 0x1: edge="body"
            elif width < 16: edge="left" if x-left < right-x else "right"
            elif abs(x-left) <= 8: edge="left"
            elif abs(x-right) <= 8: edge="right"
            self._stop_audio()
            self.drag={"kind":kind,"id":ident,"edge":edge,"original":copy.deepcopy(item),
                       "x":x,"screen_x":event.x,"active":False,"valid":True,"trial":None}
            self._show_properties(); self.render_preview(); self.draw_timeline()
        else:
            self.drag={"kind":"seek","x":x}
            self.seek(self._x_to_frame(x)/core.FPS)

    def _timeline_move(self,event,from_scroll=False):
        drag=self.drag
        if not drag: return
        c=self.timeline; x=c.canvasx(event.x)
        if drag["kind"] == "seek":
            self.seek(self._x_to_frame(x)/core.FPS); return
        if not drag["active"] and abs(event.x-drag["screen_x"]) < 4: return
        drag["active"]=True
        drag["state"]=event.state
        self._stop_audio()
        if not from_scroll:
            if event.x < 30: c.xview_scroll(-1,"units"); x=c.canvasx(event.x)
            elif event.x > c.winfo_width()-30: c.xview_scroll(1,"units"); x=c.canvasx(event.x)
            if event.y < 30: c.yview_scroll(-1,"units")
            elif event.y > c.winfo_height()-30: c.yview_scroll(1,"units")
        origin=drag["original"]; trial=copy.deepcopy(origin)
        delta=round((x-drag["x"])*core.FPS/self.zoom)
        edge=drag["edge"]
        alt=bool(event.state & (0x20000 | 0x0008))
        if drag["kind"] == "audio":
            sample_delta=round(delta*core.RATE/core.FPS)
            if edge == "body":
                frame=self._snap_move_start(round(origin["start_sample"]*core.FPS/core.RATE)+delta,
                                            round((origin["source_out"]-origin["source_in"])*core.FPS/core.RATE),
                                            "audio",origin["id"],alt)
                trial["start_sample"]=max(0,round(frame*core.RATE/core.FPS))
                # Exact edge alignment avoids a sub-frame silent gap.
                for other in self.project["audio_clips"]:
                    if other["id"] != origin["id"] and abs(core.audio_end(other)-trial["start_sample"])*self.zoom/core.RATE <= 8 and not alt:
                        trial["start_sample"]=core.audio_end(other)
            elif edge == "left":
                target_frame=self._snap_frame(round(origin["start_sample"]*core.FPS/core.RATE)+delta,
                                              "audio",origin["id"],alt)
                target_sample=round(target_frame*core.RATE/core.FPS)
                for other in self.project["audio_clips"]:
                    if other["id"]!=origin["id"] and not alt and abs(core.audio_end(other)-target_sample)*self.zoom/core.RATE<=8:
                        target_sample=core.audio_end(other)
                trial["start_sample"]=max(0,origin["start_sample"]-origin["source_in"],target_sample)
                trial["source_in"]=max(0,origin["source_in"]+trial["start_sample"]-origin["start_sample"])
            elif edge == "right":
                asset=next(a for a in self.project["audio_assets"] if a["id"]==origin["asset"])
                end_frame=self._snap_frame(round(core.audio_end(origin)*core.FPS/core.RATE)+delta,
                                           "audio",origin["id"],alt)
                target_sample=round(end_frame*core.RATE/core.FPS)
                for other in self.project["audio_clips"]:
                    if other["id"]!=origin["id"] and not alt and abs(core.audio_start(other)-target_sample)*self.zoom/core.RATE<=8:
                        target_sample=core.audio_start(other)
                trial["source_out"]=min(asset["samples"],max(origin["source_in"]+1,
                                         origin["source_in"]+target_sample-origin["start_sample"]))
            drag["valid"]=self._track_at(c.canvasy(event.y))=="audio" and core.valid_audio(self.project,trial,origin["id"])
        elif drag["kind"] == "video":
            cycle = origin["source_out_frame"] - origin["source_in_frame"]
            if edge == "body":
                trial["start"] = max(0, self._snap_move_start(origin["start"]+delta, origin["end"]-origin["start"],
                                                             "video", origin["id"], alt))
            elif edge == "left":
                target = self._snap_frame(origin["start"]+delta, "video", origin["id"], alt)
                trial["start"] = max(0, min(origin["end"]-1, target))
                if "duration_frames" not in origin and trial["start"] >= origin["start"]:
                    trial["source_in_frame"] = origin["source_in_frame"]+trial["start"]-origin["start"]
                else:
                    trial["duration_frames"] = origin["end"]-trial["start"]
                    trial["loop_offset_frame"] = (origin.get("loop_offset_frame", 0)+trial["start"]-origin["start"]) % cycle
            elif edge == "right":
                target = self._snap_frame(origin["end"]+delta, "video", origin["id"], alt)
                length = max(1, target-origin["start"])
                if "duration_frames" not in origin and length <= cycle:
                    trial["source_out_frame"] = origin["source_in_frame"]+length
                else:
                    trial["duration_frames"] = length
            trial["end"] = core.video_end(trial)
            drag["valid"] = self._track_at(c.canvasy(event.y)) == "image" and core.valid_video(self.project, trial)
        else:
            if edge == "body":
                start=self._snap_move_start(origin["start"]+delta,origin["end"]-origin["start"],
                                            drag["kind"],origin["id"],alt)
                trial["start"]=max(0,start); trial["end"]=trial["start"]+origin["end"]-origin["start"]
            elif edge == "left":
                trial["start"]=min(origin["end"]-1,self._snap_frame(origin["start"]+delta,drag["kind"],origin["id"],alt))
            elif edge == "right":
                trial["end"]=max(origin["start"]+1,self._snap_frame(origin["end"]+delta,drag["kind"],origin["id"],alt))
            elif edge == "transition":
                trial["transition"].pop("source", None); trial["transition"].pop("offset_frames", None)
                trial["transition"]["frames"]=max(1,min(origin["end"]-origin["start"],
                                                          origin["transition"]["frames"]+delta))
            valid_time = trial["start"]>=0 and trial["end"]>trial["start"]
            drag["valid"]=self._track_at(c.canvasy(event.y))==drag["kind"] and valid_time
        drag["trial"]=trial
        if drag["kind"]=="audio":
            begin,end=core.audio_start(trial)/core.RATE,core.audio_end(trial)/core.RATE
        else: begin,end=trial["start"]/core.FPS,trial["end"]/core.FPS
        self.status.set((f"{clock(begin)} → {clock(end)}  ·  길이 {clock(end-begin)}" if drag["valid"]
                         else "놓을 수 없습니다. 트랙 위치와 클립 길이를 확인하세요."))
        self._queue_drag_scroll()
        self.draw_timeline()

    def _timeline_up(self,event):
        self._cancel_drag_scroll()
        drag=self.drag; self.drag=None
        if drag and drag.get("active") and drag.get("valid") and drag.get("trial"):
            item=self._selected()
            if item and item != drag["trial"]:
                self._change(); item.update(drag["trial"]); self._refresh()
        else: self.draw_timeline()

    def _escape(self,event):
        if self.drag or self.library_drag:
            self._cancel_drag_scroll()
            self.drag=None; self.library_drag=None; self.draw_timeline(); return "break"
        return None

    def render_preview(self):
        self._refresh_video_format()
        if hasattr(self, "visual_action_buttons"):
            state = "normal" if self.selection and self.selection[0] in ("image", "video") and not self.exporting else "disabled"
            for button in self.visual_action_buttons: button.configure(state=state)
        if not self.preview.winfo_exists(): return
        w,h=self.preview.winfo_width(),self.preview.winfo_height()
        if w<20 or h<20: return
        output_width,output_height=core.project_size(self.project)
        scale=min(w/output_width,h/output_height)
        width,height=max(1,int(output_width*scale)),max(1,int(output_height*scale))
        x,y=(w-width)//2,(h-height)//2
        frame=max(0,min(core.total_frames(self.duration)-1,round(self.position*core.FPS)))
        try:
            cue=next(iter(core.active_visuals(self.project,frame)),None)
            self.preview_context.configure(text="이미지 없음 · 검은 화면" if self.duration and cue is None else "")
            key=(frame if core.dynamic_frame(self.project,frame) else
                 tuple(c["id"] for c in core.active_images(self.project,frame)),
                 tuple(t["id"] for t in self.project["texts"] if t["start"]<=frame<t["end"]),
                 width,height,self.revision)
            if key!=self.scene_cache_key or self.preview_ref is None:
                if any("source_in_frame" in c for c in core.active_visuals(self.project,frame)):
                    self._request_video_preview(key, frame)
                    picture = self.video_preview_picture if self.video_preview_key and self.video_preview_key[-1] == self.revision else None
                    if picture is not None:
                        self.preview_ref=ImageTk.PhotoImage(picture.resize((width,height)),master=self.root)
                        self.scene_cache_key = key if key == self.video_preview_key else None
                    elif self.preview_ref is None:
                        self.preview_ref=ImageTk.PhotoImage(Image.new("RGB",(width,height)),master=self.root)
                else:
                    picture=core.render_scene(self.project,frame,self._scene_warn,cache=self.layer_cache)
                    self.preview_ref=ImageTk.PhotoImage(picture.resize((width,height)),master=self.root)
                    self.scene_cache_key=key
            self.preview.delete("all"); self.preview.create_image(x,y,image=self.preview_ref,anchor="nw")
            self.preview_rect=(x,y,width,height)
            item=self._selected()
            if item and self.selection[0]=="text" and item["start"]<=frame<item["end"]:
                l,t,r,b=core.text_box(item,core.project_size(self.project))
                self.preview.create_rectangle(x+l*scale,y+t*scale,x+r*scale,y+b*scale,
                                              outline=UI_COLORS["primary"],width=2)
                for hx in (x+l*scale, x+r*scale):
                    hy=y+(t+b)*scale/2
                    self.preview.create_rectangle(hx-5,hy-5,hx+5,hy+5,
                                                  fill=UI_COLORS["primary"],outline="#ffffff")
            if item and self.selection[0] in ("image","video") and item["start"]<=frame<item["end"]:
                state=core.transform_at(item,frame)
                cx,cy=x+state["x"]*scale,y+state["y"]*scale
                try: bounds=core.image_bounds(self.project,item,frame)
                except (OSError,ValueError): bounds=None
                if bounds:
                    visible=self._visible_image_bounds(bounds)
                    if visible:
                        l,t,r,b=visible
                        l,t,r,b=x+l*scale,y+t*scale,x+r*scale,y+b*scale
                        self.preview.create_rectangle(l,t,r,b,outline=UI_COLORS["primary"],width=2)
                        for hx,hy in ((l,t),(r,t),(l,b),(r,b)):
                            self.preview.create_rectangle(hx-5,hy-5,hx+5,hy+5,
                                                          fill=UI_COLORS["primary"],outline="#ffffff")
                self.preview.create_oval(cx-4,cy-4,cx+4,cy+4,outline=UI_COLORS["primary"],width=2)
                self.preview.create_text(cx+8,cy-10,text=f"{state['zoom']:.0f}%",anchor="w",fill=UI_COLORS["primary"])
        except core.EditorError as e:
            self.status.set(str(e).splitlines()[0])

    def _visible_image_bounds(self,bounds):
        output_width,output_height=core.project_size(self.project)
        l,t,r,b=bounds
        visible=(max(0,min(output_width,l)),max(0,min(output_height,t)),
                 max(0,min(output_width,r)),max(0,min(output_height,b)))
        return visible if visible[2]>visible[0] and visible[3]>visible[1] else None

    def _preview_target(self, px, py):
        output_width,output_height=core.project_size(self.project)
        x,y,w,h=self.preview_rect
        if not (x <= px <= x+w and y <= py <= y+h): return None
        frame=max(0,min(core.total_frames(self.duration)-1,round(self.position*core.FPS)))
        selected=self._selected()
        if selected and self.selection[0]=="text" and selected["start"]<=frame<selected["end"]:
            l,t,r,b=core.text_box(selected,core.project_size(self.project))
            middle=y+(t+b)*h/(2*output_height)
            if abs(py-middle)<=10:
                if abs(px-(x+l*w/output_width))<=10: return "text",selected,"width_left"
                if abs(px-(x+r*w/output_width))<=10: return "text",selected,"width_right"
        text=self._preview_hit(px,py)
        if text: return "text",text,"move"
        selected_image = (selected if selected and self.selection[0] in ("image","video")
                          and selected["start"]<=frame<selected["end"] else None)
        cues = core.active_visuals(self.project,frame)
        if selected_image:
            cues = [selected_image] + [cue for cue in reversed(cues) if cue is not selected_image]
        else:
            cues = list(reversed(cues))
        for cue in cues:
            kind = "video" if "source_in_frame" in cue else "image"
            try: bounds=core.image_bounds(self.project,cue,frame)
            except (OSError,ValueError): bounds=None
            if bounds:
                l,t,r,b=bounds
                visible=self._visible_image_bounds(bounds)
                if visible:
                    vl,vt,vr,vb=visible
                    corners=((x+vl*w/output_width,y+vt*h/output_height),(x+vr*w/output_width,y+vt*h/output_height),
                             (x+vl*w/output_width,y+vb*h/output_height),(x+vr*w/output_width,y+vb*h/output_height))
                    if self.selection==(kind,cue["id"]) and any(
                            abs(px-hx)<=10 and abs(py-hy)<=10 for hx,hy in corners):
                        return kind,cue,"zoom"
                if l <= (px-x)*output_width/w <= r and t <= (py-y)*output_height/h <= b:
                    return kind,cue,"move"
        return None

    def _preview_hover(self,event):
        if self.preview_drag: return
        target=self._preview_target(event.x,event.y)
        cursor="sizing" if target and target[2]=="zoom" else (
            "sb_h_double_arrow" if target and target[2].startswith("width") else
            "fleur" if target else "crosshair")
        if str(self.preview.cget("cursor"))!=cursor: self.preview.configure(cursor=cursor)

    def _preview_down(self,event):
        self._commit_text_draft()
        focused = self.root.focus_get()
        for key, entry in self.property_entries.items():
            if entry is focused:
                self._commit_property_entry(entry, key, self.selection[1] if self.selection else None)
                break
        self.preview.focus_set()
        previous_selection = self.selection
        previous_library = self.library_selection
        target=self._preview_target(event.x,event.y)
        if not target or not self._editable():
            self.selection=None; self.library_selection=None; self.preview_drag=None
            if previous_selection is not None or previous_library is not None: self._show_properties()
            self.render_preview(); self.draw_timeline()
            return
        kind,item,mode=target
        self.selection=(kind,item["id"])
        self.library_selection=None
        state_key=self._image_edit_key(item) if kind in ("image","video") else None
        original=copy.deepcopy(item[state_key] if state_key else
                               {key:item[key] for key in ("x","y","width")})
        self.preview_drag={"kind":kind,"id":item["id"],"mode":mode,"x":event.x,"y":event.y,
                           "original":original,"state_key":state_key,"recorded":False}
        if self.selection != previous_selection: self._show_properties()
        self.render_preview(); self.draw_timeline()

    def _preview_move(self,event):
        output_width,output_height=core.project_size(self.project)
        drag=self.preview_drag
        if not drag or not self._editable(): return
        item=self._selected()
        if not item or item["id"]!=drag["id"]: return
        dx,dy=event.x-drag["x"],event.y-drag["y"]
        if not drag["recorded"] and max(abs(dx),abs(dy))<4: return
        _,_,w,h=self.preview_rect
        origin=drag["original"]
        if drag["kind"] in ("image","video"):
            trial=dict(origin)
            if drag["mode"]=="zoom":
                cx=self.preview_rect[0]+origin["x"]*w/output_width
                cy=self.preview_rect[1]+origin["y"]*h/output_height
                start=math.hypot(drag["x"]-cx,drag["y"]-cy)
                current=math.hypot(event.x-cx,event.y-cy)
                trial["zoom"]=max(10,min(500,origin["zoom"]*current/max(1,start)))
            else:
                trial["x"]=origin["x"]+dx*output_width/w
                trial["y"]=origin["y"]+dy*output_height/h
            if trial==item[drag["state_key"]]: return
        else:
            trial=dict(origin)
            if drag["mode"].startswith("width"):
                left=origin["x"]-origin["width"]/2
                right=origin["x"]+origin["width"]/2
                delta=dx*output_width/w
                if drag["mode"]=="width_left": left=min(right-80,max(right-(output_width-20),left+delta))
                else: right=max(left+80,min(left+(output_width-20),right+delta))
                trial["width"]=round(right-left)
                trial["x"]=(left+right)/2
            else:
                trial["x"]=max(0,min(output_width,origin["x"]+dx*output_width/w))
                trial["y"]=max(0,min(output_height,origin["y"]+dy*output_height/h))
            if all(item[key]==value for key,value in trial.items()): return
        if not drag["recorded"]:
            self._change(); drag["recorded"]=True
        else: self.revision += 1
        if drag["kind"] in ("image","video"):
            item[drag["state_key"]].update(trial)
            if drag["kind"]=="video": item["to"] = dict(item["from"])
            item.pop("legacy_native",None)
        else: item.update(trial)
        self.scene_cache_key=None; self.render_preview(); self._sync_preview_properties()

    def _preview_up(self,event):
        drag=self.preview_drag
        self.preview_drag=None
        if drag and drag["recorded"]:
            self._refresh(False); self._sync_preview_properties()

    def seek(self,seconds):
        self._commit_text_draft()
        self.position=max(0,min(self.duration,seconds))
        if self.playing:
            self._stop_audio()
            if self.play_thread: self.play_thread.join(timeout=1)
            self._start_audio()
        self.time_label.set(clock(self.position)+" / "+clock(self.duration))
        self.draw_timeline(); self.render_preview()

    def _start_audio(self):
        clips = core.timeline_audio(self.project)
        paths = {key:value["pcm"] for key,value in self.audio_cache.items()}
        paths.update({"video:"+key:value["pcm"] for key,value in self.video_cache.items() if value.get("pcm")})
        if not self.duration: return
        if any(c["asset"] not in paths for c in clips) or any(c["asset"] not in self.video_cache for c in self.project["videos"]):
            self.status.set("음원 분석이 끝나면 재생할 수 있습니다."); return
        self.play_stop=threading.Event(); cancel=self.play_stop
        self.playing=True; self._set_play_button(True)
        start_sample=min(core.duration_samples(self.project),round(self.position*core.RATE))
        self.play_epoch=start_sample/core.RATE
        clips=copy.deepcopy(clips)
        final=core.duration_samples(self.project)
        if start_sample >= final: self.position=0; self.play_epoch=0; start_sample=0
        self.silent_playback = not clips
        self.play_frames=0
        if self.silent_playback:
            self.play_clock=time.monotonic(); return
        def worker():
            try:
                import sounddevice as sd
                meter_at = 0
                with core.AudioMixer(clips, paths) as mixer, \
                        sd.RawOutputStream(samplerate=core.RATE,channels=2,dtype="float32",blocksize=2048) as stream:
                    if cancel.is_set(): return
                    self.play_latency=stream.latency
                    cursor=start_sample
                    while cursor<final and not cancel.is_set():
                        count=min(2048,final-cursor)
                        raw=mixer.read(cursor,count)
                        if time.monotonic() >= meter_at:
                            self.events.put(("audio_meter", cancel, core.pcm_peak_db(raw)))
                            meter_at = time.monotonic() + .1
                        stream.write(raw)
                        if cancel.is_set(): return
                        cursor+=count; self.play_frames+=count
                if not cancel.is_set(): self.events.put(("play_end", cancel))
            except Exception as e:
                if not cancel.is_set(): self.events.put(("play_error","오디오 재생 실패: 장치를 확인하세요.\n"+str(e), cancel))
        self.play_thread=threading.Thread(target=worker,daemon=True); self.play_thread.start()

    def _tick(self):
        if self.playing:
            elapsed = (time.monotonic()-self.play_clock if self.silent_playback else
                       max(0,self.play_frames/core.RATE-self.play_latency))
            self.position=min(self.duration,self.play_epoch+elapsed)
            self.time_label.set(clock(self.position)+" / "+clock(self.duration))
            self._move_playhead_only(); self.render_preview()
            if self.silent_playback and self.position >= self.duration: self._stop_audio()
        self.root.after(33,self._tick)

    def start_export(self):
        if self._activate_export_dialog(): return
        self._commit_text_draft()
        if self.video_pending or self.audio_pending or ("relink", None) in self.media_job_cancels:
            messagebox.showwarning("내보내기", "영상·음원 준비가 끝날 때까지 기다리세요."); return
        if any(c["asset"] not in self.audio_cache for c in self.project["audio_clips"]):
            messagebox.showwarning("내보내기", "음원 분석이 끝날 때까지 기다리세요."); return
        if any(c["asset"] not in self.video_cache for c in self.project["videos"]):
            messagebox.showwarning("내보내기", "영상 준비가 끝날 때까지 기다리세요."); return
        if not self.duration:
            messagebox.showwarning("내보내기", "타임라인에 음악 또는 영상을 배치하세요."); return
        return super().start_export()

    def _begin_export(self,path):
        self._commit_text_draft()
        if Path(path).exists():
            if self.export_dialog and self.export_dialog.winfo_exists():
                self.export_status_label.configure(text="같은 이름의 파일이 있습니다. 다른 이름을 입력하세요.")
            else: messagebox.showerror("파일 충돌","같은 이름의 파일이 있습니다.")
            return
        try: ffmpeg=self.tool("ffmpeg")
        except core.EditorError as e: messagebox.showerror("내보내기",str(e)); return
        self._stop_audio(); self.exporting=True; self.export_cancel=threading.Event(); self.progress.set(0)
        self.progressbar.stop(); self.progressbar.configure(mode="determinate")
        self.cancel_button.configure(state="normal"); self._show_job_controls(running=True)
        self.status.set("MP4 내보내는 중…")
        if self.export_dialog and self.export_dialog.winfo_exists():
            self.export_status_label.configure(text="MP4 만드는 중…")
            self.export_start_button.configure(state="disabled")
            self.export_cancel_button.configure(text="작업 취소")
        snapshot=copy.deepcopy(self.project); duration=self.duration; cancel=self.export_cancel
        self.export_size = core.project_size(snapshot)
        quality = self.export_quality_var.get() if hasattr(self, "export_quality_var") else core.DEFAULT_EXPORT_QUALITY
        acceleration = core.EXPORT_ACCELERATIONS[self.export_acceleration_var.get()] if hasattr(self, "export_acceleration_var") else "cpu"
        audio_mode = core.EXPORT_AUDIO_MODES[self.export_audio_var.get()] if hasattr(self, "export_audio_var") else "original"
        self.export_encoder_status = ""
        self.export_audio_status = ""
        paths={key:value["pcm"] for key,value in self.audio_cache.items()}
        paths.update({"video:"+key:value["pcm"] for key,value in self.video_cache.items() if value.get("pcm")})
        def worker():
            try:
                result=core.export_video(snapshot,duration,path,ffmpeg,cancel,
                                         lambda n:self.events.put(("progress",n)),paths,quality=quality,acceleration=acceleration,
                                         on_encoder=lambda message:self.events.put(("encoder_status",message)), audio_mode=audio_mode,
                                         on_audio=lambda message:self.events.put(("audio_status",message)))
                self.events.put(("export_done",result))
            except Exception as e:
                runtime.log_failure("export", e)
                self.events.put(("export_error",str(e)))
        self.export_thread=threading.Thread(target=worker,daemon=True); self.export_thread.start()

    def _retire_cache(self, owner, readers):
        if any(reader and reader.is_alive() for reader in readers):
            self.root.after(500, self._retire_cache, owner, readers)
        else:
            self.media_executor.submit(disk_cache.release_project, owner)

    def _poll(self):
        while True:
            try: event = self.events.get_nowait()
            except queue.Empty: break
            kind = event[0]
            if kind == "retire_cache":
                self._retire_cache(event[1], event[2])
            elif kind.startswith("video_preview"):
                self._handle_preview_event(event)
            elif kind.startswith("video_"):
                self._handle_video_event(event)
            elif kind in ("play_end", "play_error", "audio_meter"):
                self._handle_playback_event(event)
            elif kind in ("audio_ready_v2", "audio_error_v2", "audio_cancel_v2"):
                self._handle_audio_event(event)
            else:
                self._handle_export_event(event)
        self.root.after(33, self._poll)

    def _handle_preview_event(self, event):
        kind = event[0]
        if kind=="video_preview":
            _,key,picture=event
            if key[-1] != self.revision: return
            self.video_preview_key=key; self.video_preview_picture=picture
            self.scene_cache_key=None; self.render_preview()
        elif kind=="video_preview_error":
            if event[1] == self.preview_requested:
                self.status.set(event[2].splitlines()[0]); self._stop_audio()

    def _handle_video_event(self, event):
        kind = event[0]
        if kind=="video_ready":
            _,ident,token,prepared=event
            if self.video_generation_by_id.get(ident)!=token: return
            self._video_job_finished(ident)
            asset=next((a for a in self.project["video_assets"] if a["id"]==ident),None)
            if not asset: return
            if not self._apply_video_metadata(asset, prepared): return
            self.video_cache[ident]=prepared
            self.revision+=1
            if not self.video_pending:
                self.progress.set(100)
                self.status.set("영상 가져오기 100% 완료. 타임라인에 배치하세요.")
            self._refresh()
        elif kind=="video_progress":
            _,ident,token,percent,stage=event
            if self.video_pending.get(ident)!=token: return
            self.video_progress[ident]=(percent,stage)
            self._update_video_import_display()
        elif kind=="video_error":
            _,ident,token,error=event
            if self.video_generation_by_id.get(ident)!=token: return
            self._video_job_finished(ident)
            self.video_progress[ident]=(None, "가져오기 취소됨" if self.video_cancel.is_set() else "가져오기 실패")
            self._update_video_import_display()
            if not self.video_pending: self.status.set(error.splitlines()[0])
            if not self.video_cancel.is_set(): messagebox.showerror("영상 오류",error)

    def _handle_audio_event(self, event):
        kind = event[0]
        if kind=="audio_ready_v2":
            if self.audio_generation_by_id.get(event[1]) != event[2]: return
            _, ident, token, pcm, bins, samples, auto_place = event
            self.media_job_cancels.pop(("audio", ident),None)
            self.audio_pending.pop(ident,None)
            asset=next((a for a in self.project["audio_assets"] if a["id"]==ident),None)
            if not asset: return
            if not self._audio_metadata(asset, samples):
                self.progressbar.stop()
                self.cancel_button.configure(state="disabled")
                self._show_job_controls()
                self._update_audio_import_display()
                return
            self.audio_cache[ident]={"pcm":pcm,"bins":bins,"samples":samples,"path":asset["path"]}
            self.progressbar.stop(); self.cancel_button.configure(state="disabled")
            self._show_job_controls(); self.status.set("음원 분석 완료. 타임라인에 배치하세요.")
            self._refresh()
            if auto_place and not self.project["audio_clips"] and self.project["audio_assets"][0]["id"]==ident:
                self.place_audio(ident,0)
            self._update_audio_import_display()
        elif kind=="audio_error_v2":
            _,ident,token,error=event
            if self.audio_generation_by_id.get(ident)==token:
                self.media_job_cancels.pop(("audio", ident),None)
                self.audio_pending.pop(ident,None)
                self.progressbar.stop(); self._show_job_controls()
                self.status.set(error.splitlines()[0]); messagebox.showerror("음원 오류",error)
                self._update_audio_import_display()
        elif kind=="audio_cancel_v2":
            if self.audio_generation_by_id.get(event[1])!=event[2]: return
            self.media_job_cancels.pop(("audio", event[1]),None)
            self.audio_pending.pop(event[1],None)
            self.progressbar.stop(); self._show_job_controls(); self.status.set("음원 분석을 취소했습니다.")
            self._update_audio_import_display()

    def _handle_playback_event(self, event):
        kind = event[0]
        if kind=="play_error":
            if event[-1] is not self.play_stop or self.play_stop.is_set(): return
            self._stop_audio(); self.status.set(event[1].splitlines()[0]); messagebox.showerror("재생 오류",event[1])
        elif kind=="audio_meter":
            if self.playing and event[1] is self.play_stop and not event[1].is_set():
                peak = event[2]
                self.audio_meter_var.set((f"피크 {peak:.1f} dBFS" if math.isfinite(peak) else "피크 -∞ dBFS")
                                         + (" · 주의" if peak >= -.1 else ""))
        elif kind=="play_end":
            if event[-1] is not self.play_stop or self.play_stop.is_set(): return
            self._stop_audio(); self.position=self.duration; self._refresh(False)

    def _handle_export_event(self, event):
        kind = event[0]
        if kind=="progress":
            self.progress.set(event[1]); self.status.set(f"MP4 내보내는 중… {event[1]}%")
            if self.export_dialog and self.export_dialog.winfo_exists():
                self.export_status_label.configure(text=f"MP4 만드는 중… {event[1]}%")
        elif kind=="encoder_status":
            self.export_encoder_status = event[1]; self.status.set(event[1])
            if self.export_dialog and self.export_dialog.winfo_exists():
                self.export_status_label.configure(text=event[1])
        elif kind=="audio_status":
            self.export_audio_status = event[1]; self.status.set(event[1])
            if self.export_dialog and self.export_dialog.winfo_exists():
                self.export_status_label.configure(text=event[1])
        elif kind=="export_done":
            self.exporting=False; self.last_output=event[1]; self.progress.set(100)
            self.render_preview()
            self.cancel_button.configure(state="disabled")
            self.open_file.configure(state="normal"); self.open_folder.configure(state="normal")
            self._show_job_controls(complete=True); self.status.set("완료: "+str(event[1]))
            if self.export_dialog and self.export_dialog.winfo_exists():
                self._show_export_result(event[1])
        elif kind=="export_error":
            self.exporting=False; self.cancel_button.configure(state="disabled")
            self.render_preview()
            self._show_job_controls(); self.status.set(event[1].splitlines()[0])
            if self.export_dialog and self.export_dialog.winfo_exists():
                self.export_status_label.configure(text=event[1].splitlines()[0])
                self.export_start_button.configure(state="normal")
                self.export_cancel_button.configure(text="닫기")
            elif "취소" not in event[1]: messagebox.showerror("변환 오류",event[1])

    def close(self):
        self._commit_text_draft()
        if self.exporting:
            self.export_cancel.set(); self.root.after(100,self.close); return
        if not self._confirm_dirty(): return
        self._discard_recovery()
        self._save_ui_settings(); self._stop_audio(); self.audio_cancel.set()
        self._dispose_videos()
        self.media_executor.shutdown(wait=False)
        self._dispose_pcm(); self.root.destroy()
