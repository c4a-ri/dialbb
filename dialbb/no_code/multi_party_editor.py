#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Copyright C4A Research Institute, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tkinter UI for preparing multi-party conversation participants."""

import argparse
import math
import os
import re
import shutil
import tempfile
import tkinter as tk
import zipfile
import zlib
from copy import deepcopy
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Mapping

import yaml

from dialbb.no_code.gui_utils import child_position, gui_text
from dialbb.no_code.multi_party_test import MultiPartyTest, enabled_participants
from dialbb.paths import NC_PATH


MULTI_PARTY_TEMPLATE_DIR = os.path.join(
    NC_PATH, "templates", "multi_party"
)
MULTI_PARTY_WORKSPACE_DIR = os.path.join(
    os.path.expanduser("~"), ".dialbb_nc", "multi_party"
)
MANIFEST_FILE = "participants.yml"
MAX_SETUP_BYTES = 32 * 1024 * 1024
DEFAULT_MODEL = "gpt-5.6-luna"


def _yaml_content(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def _write_settings(
    workspace_dir: str,
    manifest: dict[str, Any],
    files: Mapping[str, str | dict[str, Any]] | None = None,
) -> None:
    """Stage all settings and restore replaced files if publishing fails."""
    workspace = Path(workspace_dir)
    updates = {**(files or {}), MANIFEST_FILE: manifest}
    workspace.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".settings-", dir=workspace))
    pending = staging / "pending"
    backups = staging / "backups"
    replaced: list[str] = []
    keep_backups = False
    try:
        pending.mkdir()
        backups.mkdir()
        for filename, content in updates.items():
            if isinstance(content, dict):
                content = _yaml_content(content)
            (pending / filename).write_text(content, encoding="utf-8", newline="\n")
            target = workspace / filename
            if target.exists():
                shutil.copy2(target, backups / filename)
        for filename in updates:
            os.replace(pending / filename, workspace / filename)
            replaced.append(filename)
    except OSError as error:
        rollback_errors = []
        for filename in reversed(replaced):
            backup = backups / filename
            target = workspace / filename
            try:
                if backup.exists():
                    os.replace(backup, target)
                else:
                    target.unlink(missing_ok=True)
            except OSError as rollback_error:
                rollback_errors.append(str(rollback_error))
        if rollback_errors:
            keep_backups = True
            details = "\n".join(rollback_errors)
            raise OSError(f"{error}\n{details}\n{backups}") from error
        raise
    finally:
        if not keep_backups:
            shutil.rmtree(staging, ignore_errors=True)


def _read_manifest(workspace_dir: str) -> dict[str, Any]:
    manifest_path = os.path.join(workspace_dir, MANIFEST_FILE)
    if not os.path.isfile(manifest_path):
        return {"language": "ja", "participants": []}
    with open(manifest_path, encoding="utf-8") as file:
        return _parse_manifest(yaml.safe_load(file) or {})


def _parse_manifest(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict) or not isinstance(
        manifest.get("participants", []), list
    ):
        raise ValueError("Invalid multi-party participants file.")
    manifest.setdefault("language", "ja")
    if manifest["language"] not in ("ja", "en"):
        raise ValueError("Unsupported language in participants file.")
    manifest.setdefault("participants", [])
    for participant in manifest["participants"]:
        if (
            not isinstance(participant, dict)
            or participant.get("type") not in ("bot", "user")
            or not isinstance(participant.get("name"), str)
            or not participant["name"].strip()
            or not isinstance(participant.get("enabled", True), bool)
        ):
            raise ValueError("Invalid participant entry in participants file.")
        if participant["type"] == "bot" and (
            not isinstance(participant.get("config"), str)
            or os.path.basename(participant["config"]) != participant["config"]
            or not participant["config"].endswith(".yml")
        ):
            raise ValueError("Invalid bot configuration in participants file.")
    if len(_participant_names(manifest)) != len(manifest["participants"]):
        raise ValueError("Participant names must be unique.")
    return manifest


def _load_bot_config(workspace_dir: str, participant: dict[str, Any]) -> dict[str, Any]:
    filename = participant.get("config")
    if (
        not isinstance(filename, str)
        or os.path.basename(filename) != filename
        or not filename.endswith(".yml")
    ):
        raise ValueError("Invalid bot configuration path.")
    config_path = os.path.join(workspace_dir, filename)
    with open(config_path, encoding="utf-8") as file:
        return _parse_bot_config(yaml.safe_load(file), filename)


def _parse_bot_config(config: Any, filename: str) -> dict[str, Any]:
    if not isinstance(config, dict) or not isinstance(config.get("blocks"), list):
        raise ValueError(f"Invalid bot configuration: {filename}")
    try:
        _bot_block(config)
    except StopIteration:
        raise ValueError(f"No LLMDialogue block found in {filename}.") from None
    return config


def _bot_block(config: dict[str, Any]) -> dict[str, Any]:
    return next(
        item for item in config["blocks"]
        if isinstance(item, dict)
        and isinstance(item.get("block_class"), str)
        and item["block_class"].endswith(".LLMDialogue")
    )


def _unique_default_name(manifest: dict[str, Any], language: str, kind: str) -> str:
    defaults = {
        ("ja", "bot"): "田中",
        ("en", "bot"): "John",
        ("ja", "user"): "山田",
        ("en", "user"): "Lisa",
    }
    base = defaults[(language, kind)]
    names = {item["name"] for item in manifest["participants"]}
    if base not in names:
        return base
    index = 2
    while f"{base}{index}" in names:
        index += 1
    return f"{base}{index}"


def _participant_files(manifest, read_text) -> dict[str, str]:
    """Collect only files referenced by the editor, including disabled bots."""
    files = {}
    for participant in manifest["participants"]:
        if participant["type"] != "bot":
            continue
        name = participant["config"]
        if not re.fullmatch(r"config[0-9]+\.yml", name) or name in files:
            raise ValueError(f"Invalid or duplicate configuration: {name}")
        files[name] = read_text(name)
        config = _parse_bot_config(yaml.safe_load(files[name]), name)
        block = _bot_block(config)
        if len(config["blocks"]) != 1 or block["block_class"] != (
            "dialbb.builtin_blocks.llm_dialogue.LLMDialogue"
        ):
            raise ValueError(f"Unsupported bot block: {name}")
        prompt = block.get("prompt_template")
        if not isinstance(prompt, str) or not re.fullmatch(
            r"prompt_(?:config|template)[0-9]+\.txt", prompt
        ):
            raise ValueError(f"Invalid prompt filename in {name}")
        files[prompt] = read_text(prompt)
    return files


def _export_participants(path: str, workspace_dir: str, manifest: dict[str, Any]) -> None:
    files = _participant_files(
        manifest, lambda name: (Path(workspace_dir) / name).read_text(encoding="utf-8")
    )
    files[MANIFEST_FILE] = _yaml_content(manifest)
    if sum(len(content.encode("utf-8")) for content in files.values()) > MAX_SETUP_BYTES:
        raise ValueError("Participant data exceeds 32 MiB.")
    with tempfile.TemporaryDirectory(dir=Path(path).parent) as temp:
        archive = Path(temp) / "participants.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, content in files.items():
                zf.writestr(name, content)
        os.replace(archive, path)


def _read_participant_zip(path: str) -> tuple[dict[str, Any], dict[str, str]]:
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if len(names) != len(zf.infolist()) or sum(
            entry.file_size for entry in zf.infolist()
        ) > MAX_SETUP_BYTES:
            raise ValueError("Duplicate entries or participant data exceeds 32 MiB.")

        def read_text(name: str) -> str:
            if name not in names:
                raise ValueError(f"Missing file: {name}")
            return zf.read(name).decode("utf-8")

        data = yaml.safe_load(read_text(MANIFEST_FILE))
        if not isinstance(data, dict) or "participants" not in data:
            raise ValueError("Invalid participants.yml")
        manifest = _parse_manifest(data)
        files = _participant_files(manifest, read_text)
        if names != {MANIFEST_FILE, *files}:
            raise ValueError("Unexpected files in participant ZIP.")
        return manifest, files


def _participant_names(manifest: dict[str, Any]) -> set[str]:
    return {item["name"] for item in manifest["participants"]}


def _required_participant_updates(
    workspace_dir: str,
    manifest: dict[str, Any],
    old_name: str,
    new_name: str | None,
    *,
    edited_configs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    updates = dict(edited_configs or {})
    for participant in manifest["participants"]:
        if participant["type"] != "bot":
            continue
        filename = participant["config"]
        config = updates.get(filename)
        if config is None:
            config = _load_bot_config(workspace_dir, participant)
        block = _bot_block(config)
        settings = _multi_party_settings(block)
        required = settings.get("required_participants", [])
        if isinstance(required, list) and old_name in required:
            names = (
                new_name if name == old_name else name
                for name in required if name != old_name or new_name is not None
            )
            settings["required_participants"] = list(dict.fromkeys(names))
            updates[filename] = config
    return updates


def _multi_party_settings(block: dict[str, Any]) -> dict[str, Any]:
    settings = block.get("multi_party")
    if isinstance(settings, dict):
        return settings
    return block if settings is True else {}


def _start_warnings(workspace_dir: str, manifest: dict[str, Any]) -> list[str]:
    participants = enabled_participants(manifest["participants"])
    names = _participant_names(manifest)
    warnings = []
    all_bots_wait = bool(participants)
    for participant in participants:
        if participant["type"] == "user":
            all_bots_wait = False
            continue
        try:
            config = _load_bot_config(workspace_dir, participant)
        except (OSError, yaml.YAMLError, ValueError):
            all_bots_wait = False
            continue
        block = _bot_block(config)
        settings = _multi_party_settings(block)
        required = settings.get("required_participants", [])
        missing = []
        if isinstance(required, list):
            missing = [
                name for name in required if isinstance(name, str) and name not in names
            ]
        if missing:
            warnings.append(gui_text("mp_missing_required").format(
                bot=participant["name"], names=", ".join(dict.fromkeys(missing))
            ))
        first = str(block.get("first_system_utterance") or "").strip()
        can_speak_first = first and first.strip("「」") != settings.get("silence")
        can_respond = config.get("silence_timeout") or not settings.get("turn_taking_strategy")
        can_start = not missing and (can_speak_first or can_respond)
        all_bots_wait = all_bots_wait and not can_start
    if all_bots_wait:
        warnings.append(gui_text("mp_no_starting_bot"))
    return warnings


def _check_test_settings(workspace_dir: str, manifest: dict[str, Any]) -> None:
    names = _participant_names(manifest)
    for participant in enabled_participants(manifest["participants"]):
        if participant["type"] != "bot":
            continue
        config = _load_bot_config(workspace_dir, participant)
        block = _bot_block(config)
        name = participant["name"]
        if block.get("system_name") != name:
            raise ValueError(gui_text("mp_test_name_mismatch").format(name=name))
        required = _multi_party_settings(block).get("required_participants", [])
        if isinstance(required, list):
            missing = list(dict.fromkeys(
                item for item in required if isinstance(item, str) and item not in names
            ))
            if missing:
                raise ValueError(gui_text("mp_missing_required").format(
                    bot=name, names=", ".join(missing)
                ))


def _open_test_log(parent: tk.Misc, test: MultiPartyTest) -> tk.Toplevel:
    dialog = tk.Toplevel(parent)
    dialog.title(gui_text("mp_test_log"))
    child_position(parent, dialog, width=800, height=530)
    dialog.transient(parent)
    logs = [(gui_text("mp_test_hub"), test.hub_log)]
    logs.extend((name, path) for name, path in test.spoke_logs.items())
    selector = ttk.Combobox(
        dialog, state="readonly", values=[f"{index}. {name}" for index, (name, _) in enumerate(logs, 1)]
    )
    selector.current(0)
    selector.pack(fill=tk.X, padx=10, pady=(10, 5))
    log_path = ttk.Entry(dialog)
    log_path.insert(0, str(test.log_dir))
    log_path.configure(state="readonly")
    log_path.pack(fill=tk.X, padx=10, pady=5)
    view = scrolledtext.ScrolledText(dialog, state="disabled", wrap=tk.WORD)
    view.pack(fill=tk.BOTH, expand=True, padx=10, pady=(5, 10))
    previous_index = None
    previous = ""
    timer = None

    def render_log(_event=None) -> None:
        nonlocal previous, previous_index
        index = selector.current()
        path = logs[index][1]
        try:
            with path.open("rb") as file:
                size = file.seek(0, os.SEEK_END)
                file.seek(max(0, size - 65536))
                contents = file.read(65536).decode("utf-8", errors="replace").replace("\r\n", "\n")
        except FileNotFoundError:
            contents = ""
        except OSError as error:
            contents = str(error)
        changed_log = index != previous_index
        if changed_log or contents != previous:
            at_end = changed_log or view.yview()[1] >= 0.99
            top_line = view.index("@0,0")
            view.configure(state="normal")
            if not changed_log and contents.startswith(previous):
                view.insert("end-1c", contents[len(previous):])
            else:
                view.delete("1.0", tk.END)
                view.insert("1.0", contents)
            if at_end:
                view.see(tk.END)
            else:
                view.yview(top_line)
            view.configure(state="disabled")
            previous = contents
            previous_index = index

    def poll_log() -> None:
        nonlocal timer
        render_log()
        timer = dialog.after(250, poll_log)

    def cancel_update(event) -> None:
        if event.widget is dialog and timer is not None:
            dialog.after_cancel(timer)

    dialog.bind("<Destroy>", cancel_update, add="+")
    selector.bind("<<ComboboxSelected>>", render_log)
    poll_log()
    return dialog


def open_multi_party_dialog(
    parent: tk.Misc, *, standalone: bool = False
) -> tk.Toplevel | None:
    """Open the participant editor without modifying the standard no-code app."""
    try:
        manifest = _read_manifest(MULTI_PARTY_WORKSPACE_DIR)
    except (OSError, yaml.YAMLError, ValueError) as error:
        messagebox.showerror(
            gui_text("mp_title"),
            gui_text("mp_load_error").format(error=error),
            parent=parent,
        )
        return None

    window = parent if standalone else tk.Toplevel(parent)
    window.title(gui_text("mp_title"))
    if standalone:
        window.geometry("760x660")
        window.deiconify()
    else:
        window.transient(parent)
        window.grab_set()
    window.minsize(620, 540)
    if not standalone:
        child_position(parent, window, width=760, height=660)

    test: MultiPartyTest | None = None
    log_window: tk.Toplevel | None = None
    close_after_test = False
    test_poll_id = None

    def finish_close() -> None:
        if standalone:
            parent.quit()
            window.withdraw()
        else:
            window.destroy()

    def close_window() -> None:
        nonlocal close_after_test
        if test is not None and test.active:
            close_after_test = True
            test.stop()
        else:
            finish_close()

    def window_destroyed(event) -> None:
        if event.widget is window:
            if test_poll_id is not None:
                window.after_cancel(test_poll_id)
            if test is not None and test.active:
                test.stop()

    language_var = tk.StringVar(value=manifest["language"])
    application_frame = ttk.Labelframe(window, text=gui_text("main_title_1"), padding=(10, 4))
    application_frame.pack(fill=tk.X, padx=10, pady=(10, 0))
    application_frame.columnconfigure((0, 1, 2), weight=1)
    app_label = ttk.Label(application_frame)
    app_label.grid(row=0, column=0, columnspan=3, sticky="ew", padx=5)
    archive_dir = ""
    participants_frame = ttk.Labelframe(
        window, text=gui_text("mp_participants"), padding=8
    )
    participants_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(10, 5))

    language_frame = ttk.Frame(window)
    language_frame.pack(fill=tk.X, padx=10, pady=5)
    ttk.Label(language_frame, text=gui_text("mp_language")).pack(side=tk.LEFT)
    language_box = ttk.Combobox(
        language_frame,
        textvariable=language_var,
        values=("ja", "en"),
        state="readonly",
        width=8,
    )
    language_box.pack(side=tk.LEFT, padx=6)

    edit_frame = ttk.Frame(window)
    edit_frame.pack(fill=tk.X, padx=10, pady=5)

    table = ttk.Frame(participants_frame)
    table.pack(fill=tk.BOTH, expand=True)
    tree = ttk.Treeview(
        table,
        columns=("kind", "name", "status", "config"),
        show="headings",
        selectmode="browse",
        height=12,
    )
    tree.heading("kind", text=gui_text("mp_type"))
    tree.heading("name", text=gui_text("mp_name"))
    tree.heading("status", text=gui_text("mp_status"))
    tree.heading("config", text=gui_text("mp_config"))
    tree.column("kind", width=120, stretch=False)
    tree.column("name", width=180)
    tree.column("status", width=100, stretch=False, anchor=tk.CENTER)
    tree.column("config", width=220)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scrollbar = ttk.Scrollbar(
        table, orient=tk.VERTICAL, command=tree.yview
    )
    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
    tree.configure(yscrollcommand=scrollbar.set)

    status_tip = None
    tip_timer = None

    def is_status_cell(event) -> bool:
        return tree.identify_region(event.x, event.y) == "cell" and tree.identify_column(event.x) == "#3"

    def hide_status_tip(_event=None) -> None:
        nonlocal status_tip, tip_timer
        if tip_timer is not None:
            tree.after_cancel(tip_timer)
            tip_timer = None
        if status_tip is not None:
            if status_tip.winfo_exists():
                status_tip.destroy()
            status_tip = None

    def show_status_tip(x: int, y: int) -> None:
        nonlocal status_tip, tip_timer
        tip_timer = None
        status_tip = tk.Toplevel(tree)
        status_tip.overrideredirect(True)
        status_tip.geometry(f"+{x + 12}+{y + 18}")
        ttk.Label(
            status_tip, text=gui_text("mp_status_tooltip"),
            relief=tk.SOLID, borderwidth=1, padding=(6, 4),
        ).pack()

    def hover_status(event) -> None:
        nonlocal tip_timer
        if (test is not None and test.active) or not is_status_cell(event):
            hide_status_tip()
        elif tip_timer is None and status_tip is None:
            tip_timer = tree.after(500, show_status_tip, event.x_root, event.y_root)

    warnings: list[str] = []
    warning_button = ttk.Button(
        window, text=gui_text("mp_start_warnings"),
        command=lambda: messagebox.showwarning(
            gui_text("mp_start_warnings"), "\n\n".join(warnings), parent=window
        ),
    )

    def refresh() -> None:
        app_label.configure(text=f"{gui_text('main_app_name')}: {manifest.get('app_name', '')}")
        hide_status_tip()
        tree.delete(*tree.get_children())
        for index, participant in enumerate(manifest["participants"]):
            kind = gui_text("mp_bot" if participant["type"] == "bot" else "mp_user")
            status = gui_text("mp_enabled" if participant.get("enabled", True) else "mp_disabled")
            tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(kind, participant["name"], status, participant.get("config", "")),
            )
        warnings[:] = _start_warnings(MULTI_PARTY_WORKSPACE_DIR, manifest)
        if warnings:
            warning_button.pack(before=button_frame, anchor=tk.W, padx=14, pady=4)
        else:
            warning_button.pack_forget()
        update_test_controls()

    def selected_participant() -> tuple[int, dict[str, Any]] | None:
        selection = tree.selection()
        if not selection:
            messagebox.showwarning(
                gui_text("mp_title"), gui_text("mp_select_prompt"), parent=window
            )
            return None
        index = int(selection[0])
        return index, manifest["participants"][index]

    def toggle_participant() -> None:
        if test is not None and test.active:
            return
        selected = selected_participant()
        if selected is None:
            return
        index, participant = selected
        updated_manifest = deepcopy(manifest)
        updated_manifest["participants"][index]["enabled"] = not participant.get("enabled", True)
        try:
            _write_settings(MULTI_PARTY_WORKSPACE_DIR, updated_manifest)
        except (OSError, yaml.YAMLError, ValueError) as error:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_save_error").format(error=error),
                parent=window,
            )
            return
        manifest.update(updated_manifest)
        refresh()
        tree.selection_set(str(index))

    def open_participant(event) -> None:
        row = tree.identify_row(event.y)
        if not row:
            return
        tree.selection_set(row)
        if is_status_cell(event):
            toggle_participant()
        else:
            edit_selected()

    def add_participant(kind: str) -> None:
        if test is not None and test.active:
            return
        language = language_var.get()
        if kind == "bot":
            _open_bot_editor(
                window,
                manifest,
                None,
                _unique_default_name(manifest, language, kind),
                on_saved=refresh,
            )
            return
        _open_name_editor(
            window,
            manifest,
            None,
            _unique_default_name(manifest, language, kind),
            on_saved=refresh,
        )

    def edit_selected() -> None:
        if test is not None and test.active:
            return
        selected = selected_participant()
        if selected is None:
            return
        index, participant = selected
        if participant["type"] == "bot":
            try:
                config = _load_bot_config(MULTI_PARTY_WORKSPACE_DIR, participant)
            except (OSError, yaml.YAMLError, ValueError) as error:
                messagebox.showerror(
                    gui_text("mp_title"),
                    gui_text("mp_load_error").format(error=error),
                    parent=window,
                )
                return
            _open_bot_editor(
                window,
                manifest,
                index,
                participant["name"],
                config=config,
                on_saved=refresh,
            )
        else:
            _open_name_editor(
                window,
                manifest,
                index,
                participant["name"],
                on_saved=refresh,
            )

    def remove_selected() -> None:
        if test is not None and test.active:
            return
        selected = selected_participant()
        if selected is None:
            return
        index, participant = selected
        if not messagebox.askyesno(
            gui_text("mp_title"),
            gui_text("mp_remove_confirm").format(name=participant["name"]),
            parent=window,
        ):
            return
        updated_manifest = deepcopy(manifest)
        updated_manifest["participants"].pop(index)
        try:
            configs = _required_participant_updates(
                MULTI_PARTY_WORKSPACE_DIR, updated_manifest, participant["name"], None
            )
            _write_settings(MULTI_PARTY_WORKSPACE_DIR, updated_manifest, configs)
        except (OSError, yaml.YAMLError, ValueError) as error:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_save_error").format(error=error),
                parent=window,
            )
            return
        manifest.update(updated_manifest)
        if participant["type"] == "bot":
            try:
                _remove_bot_files(
                    MULTI_PARTY_WORKSPACE_DIR,
                    participant,
                    manifest["participants"],
                )
            except (OSError, yaml.YAMLError, ValueError) as error:
                messagebox.showwarning(
                    gui_text("mp_title"),
                    gui_text("mp_cleanup_error").format(error=error),
                    parent=window,
                )
        refresh()

    def replace_setup(loaded, files, parent) -> bool:
        if manifest["participants"] and not messagebox.askyesno(
            gui_text("mp_title"), gui_text("mp_replace_setup"), parent=parent
        ):
            return False
        try:
            _write_settings(MULTI_PARTY_WORKSPACE_DIR, loaded, files)
        except (OSError, ValueError, yaml.YAMLError) as error:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_save_error").format(error=error), parent=parent
            )
            return False
        manifest.clear()
        manifest.update(loaded)
        language_var.set(manifest["language"])
        refresh()
        return True

    def create_app() -> None:
        dialog = tk.Toplevel(window)
        dialog.title(gui_text("cre_title"))
        dialog.transient(window)
        previous_grab = window.grab_current()
        dialog.grab_set()
        language = tk.StringVar(dialog, manifest["language"])
        choices = ttk.Labelframe(dialog, text=gui_text("cre_language"), padding=10)
        choices.pack(padx=5, pady=5)
        for value, label in (("en", "cre_english"), ("ja", "cre_japanese")):
            ttk.Radiobutton(
                choices, text=gui_text(label), value=value, variable=language
            ).pack(side=tk.LEFT, padx=5)

        def close() -> None:
            dialog.destroy()
            if previous_grab is not None:
                previous_grab.grab_set()

        def create() -> None:
            nonlocal archive_dir
            lang = language.get()
            setup = {"language": lang, "participants": [], "app_name": f"template_{lang}"}
            if replace_setup(setup, {}, dialog):
                archive_dir = ""
                close()

        dialog.protocol("WM_DELETE_WINDOW", close)
        ttk.Button(dialog, text=gui_text("btn_cancel"), command=close).pack(side=tk.RIGHT, padx=5)
        ttk.Button(dialog, text=gui_text("btn_ok"), command=create).pack(side=tk.RIGHT, padx=5)
        child_position(window, dialog, width=270, height=130)

    def save_zip() -> None:
        nonlocal archive_dir
        path = filedialog.asksaveasfilename(
            parent=window, title=gui_text("msg_appfile_export"), defaultextension=".zip",
            initialdir=archive_dir,
            filetypes=[("ZIP", "*.zip")],
        )
        if not path:
            return
        try:
            updated = dict(manifest, app_name=Path(path).stem)
            _export_participants(path, MULTI_PARTY_WORKSPACE_DIR, updated)
            _write_settings(MULTI_PARTY_WORKSPACE_DIR, updated)
            archive_dir = os.path.dirname(path)
            manifest.update(updated)
            refresh()
        except (OSError, ValueError, yaml.YAMLError) as error:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_save_error").format(error=error), parent=window
            )

    def load_zip() -> None:
        nonlocal archive_dir
        path = filedialog.askopenfilename(
            parent=window, title=gui_text("msg_appfile_select"), initialdir=archive_dir,
            filetypes=[("ZIP", "*.zip")]
        )
        if not path:
            return
        try:
            loaded, files = _read_participant_zip(path)
        except (OSError, ValueError, yaml.YAMLError, zipfile.BadZipFile,
                RuntimeError, EOFError, zlib.error) as error:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_load_error").format(error=error), parent=window
            )
            return
        loaded["app_name"] = Path(path).stem
        if replace_setup(loaded, files, window):
            archive_dir = os.path.dirname(path)
            messagebox.showinfo(
                gui_text("main_title_1"), loaded["app_name"] + gui_text("msg_info_appload"),
                parent=window,
            )

    def update_test_controls() -> None:
        active = test is not None and test.active
        if active:
            hide_status_tip()
        state = "disabled" if active else "normal"
        for button in edit_buttons:
            button.configure(state=state)
        language_box.configure(state="disabled" if active else "readonly")
        limit_entry.configure(state=state)
        toggle_button.configure(state="normal" if tree.selection() and not active else "disabled")
        has_enabled = any(participant.get("enabled", True) for participant in manifest["participants"])
        test_button.configure(state="normal" if has_enabled and not active else "disabled")
        stop_button.configure(state="normal" if active and test.state != "stopping" else "disabled")
        log_button.configure(state="normal" if test is not None else "disabled")

    def poll_test() -> None:
        nonlocal test_poll_id
        test_poll_id = None
        test.poll()
        status_var.set(gui_text(f"mp_test_{test.state}").format(
            names=", ".join(test.missing), error=test.error
        ))
        update_test_controls()
        if test.active:
            test_poll_id = window.after(125, poll_test)
        elif close_after_test:
            finish_close()

    def show_test_log() -> None:
        nonlocal log_window
        if test is None:
            return
        if log_window is not None and log_window.winfo_exists():
            log_window.deiconify()
            log_window.lift()
            return
        log_window = _open_test_log(window, test)

    def start_test() -> None:
        nonlocal test
        participants = enabled_participants(manifest["participants"])
        if not participants or (test is not None and test.active):
            return
        value = limit_var.get().strip()
        try:
            max_turns = int(value) if value else None
            if max_turns is not None and max_turns < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror(gui_text("btn_chat_start"), gui_text("mp_test_invalid_limit"), parent=window)
            return
        try:
            _check_test_settings(MULTI_PARTY_WORKSPACE_DIR, manifest)
            test = MultiPartyTest(MULTI_PARTY_WORKSPACE_DIR, deepcopy(manifest["participants"]), max_turns)
        except (OSError, yaml.YAMLError, ValueError) as error:
            messagebox.showerror(gui_text("btn_chat_start"), str(error), parent=window)
            return
        if log_window is not None and log_window.winfo_exists():
            log_window.destroy()
        poll_test()
        if all(participant["type"] == "bot" for participant in participants):
            show_test_log()

    toggle_button = ttk.Button(
        participants_frame, text=gui_text("mp_toggle_enabled"), command=toggle_participant,
    )
    toggle_button.pack(anchor=tk.E, pady=(6, 0))

    test_frame = ttk.Frame(window)
    test_frame.pack(fill=tk.X, padx=10, pady=5)
    limit_var = tk.StringVar(window, "30")
    ttk.Label(test_frame, text=gui_text("mp_test_limit")).pack(side=tk.LEFT, padx=3)
    limit_entry = ttk.Entry(test_frame, textvariable=limit_var, width=6)
    limit_entry.pack(side=tk.LEFT, padx=3)
    test_button = ttk.Button(test_frame, text=gui_text("btn_chat_start"), command=start_test)
    test_button.pack(side=tk.LEFT, padx=3)
    stop_button = ttk.Button(test_frame, text=gui_text("mp_test_stop"), command=lambda: test.stop())
    stop_button.pack(side=tk.LEFT, padx=3)
    log_button = ttk.Button(test_frame, text=gui_text("mp_test_log"), command=show_test_log)
    log_button.pack(side=tk.LEFT, padx=3)
    status_var = tk.StringVar(window)
    ttk.Label(window, textvariable=status_var, wraplength=590).pack(fill=tk.X, padx=14)

    button_frame = ttk.Frame(window)
    button_frame.pack(fill=tk.X, padx=10, pady=5)
    edit_buttons = []
    for column, (label, command) in enumerate((
        ("btn_create", create_app), ("mp_btn_load", load_zip), ("mp_btn_save", save_zip)
    )):
        button = ttk.Button(application_frame, text=gui_text(label), command=command)
        button.grid(row=1, column=column, padx=5, pady=(4, 0))
        edit_buttons.append(button)
    for label, command in (
        ("mp_add_bot", lambda: add_participant("bot")),
        ("mp_add_user", lambda: add_participant("user")),
        ("mp_edit", edit_selected),
        ("mp_remove", remove_selected),
    ):
        button = ttk.Button(edit_frame, text=gui_text(label), command=command)
        button.pack(side=tk.LEFT, padx=3)
        edit_buttons.append(button)
    ttk.Button(
        button_frame,
        text=gui_text("btn_exit"),
        command=close_window,
    ).pack(side=tk.RIGHT, padx=3)

    language_box.bind(
        "<<ComboboxSelected>>",
        lambda _event: _change_language(language_var, manifest, refresh),
    )
    tree.bind("<<TreeviewSelect>>", lambda _event: update_test_controls())
    tree.bind("<Motion>", hover_status, add="+")
    for event in ("<Leave>", "<ButtonPress>", "<MouseWheel>", "<Destroy>"):
        tree.bind(event, hide_status_tip, add="+")
    tree.bind("<Double-1>", open_participant)
    window.bind("<Destroy>", window_destroyed, add="+")
    window.protocol("WM_DELETE_WINDOW", close_window)
    refresh()
    return window


def main() -> int:
    """Launch the standalone multi-party no-code application."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "lang",
        choices=("ja", "en"),
        nargs="?",
        default="ja",
        help="Display language: ja/en",
    )
    args = parser.parse_args()
    from dialbb.no_code.gui_utils import read_gui_text_data

    read_gui_text_data(lang=args.lang)
    root = tk.Tk()
    root.withdraw()
    window = open_multi_party_dialog(root, standalone=True)
    if window is None:
        root.destroy()
        return 1
    root.mainloop()
    root.destroy()
    return 0


def _change_language(
    language_var: tk.StringVar,
    manifest: dict[str, Any],
    refresh,
) -> None:
    if manifest["participants"]:
        language_var.set(manifest["language"])
        messagebox.showinfo(
            gui_text("mp_title"), gui_text("mp_language_locked")
        )
        return
    updated_manifest = {**manifest, "language": language_var.get()}
    try:
        _write_settings(MULTI_PARTY_WORKSPACE_DIR, updated_manifest)
    except (OSError, yaml.YAMLError) as error:
        language_var.set(manifest["language"])
        messagebox.showerror(
            gui_text("mp_title"),
            gui_text("mp_save_error").format(error=error),
        )
    else:
        manifest.update(updated_manifest)
    refresh()


def _open_name_editor(
    parent: tk.Misc,
    manifest: dict[str, Any],
    participant_index: int | None,
    initial_name: str,
    on_saved,
) -> None:
    dialog = tk.Toplevel(parent)
    dialog.title(gui_text("mp_user_editor_title"))
    dialog.transient(parent)
    dialog.grab_set()
    frame = ttk.Frame(dialog, padding=12)
    frame.pack(fill=tk.BOTH, expand=True)
    name_var = tk.StringVar(value=initial_name)
    ttk.Label(frame, text=gui_text("mp_name")).grid(
        row=0, column=0, sticky=tk.W, padx=4, pady=5
    )
    name_entry = ttk.Entry(frame, textvariable=name_var, width=34)
    name_entry.grid(row=0, column=1, sticky=tk.EW, padx=4, pady=5)
    frame.columnconfigure(1, weight=1)

    def save() -> None:
        name = name_var.get().strip()
        if not name:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_name_required"), parent=dialog
            )
            return
        existing_names = _participant_names(manifest)
        if participant_index is not None:
            existing_names.discard(
                manifest["participants"][participant_index]["name"]
            )
        if name in existing_names:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_name_duplicate"), parent=dialog
            )
            return

        old_name = None
        updated_manifest = deepcopy(manifest)
        if participant_index is None:
            updated_manifest["participants"].append({"type": "user", "name": name})
        else:
            participant = updated_manifest["participants"][participant_index]
            old_name = participant["name"]
            participant["name"] = name
        try:
            configs = {}
            if old_name and old_name != name:
                configs = _required_participant_updates(
                    MULTI_PARTY_WORKSPACE_DIR, updated_manifest, old_name, name
                )
            _write_settings(MULTI_PARTY_WORKSPACE_DIR, updated_manifest, configs)
        except (OSError, yaml.YAMLError, ValueError) as error:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_save_error").format(error=error),
                parent=dialog,
            )
            return
        manifest.update(updated_manifest)
        on_saved()
        dialog.destroy()

    button_frame = ttk.Frame(frame)
    button_frame.grid(row=1, column=0, columnspan=2, sticky=tk.E, pady=(8, 0))
    _editor_buttons(dialog, button_frame, save)
    name_entry.focus_set()
    child_position(parent, dialog, width=420, height=150)


def _open_bot_editor(
    parent: tk.Misc,
    manifest: dict[str, Any],
    participant_index: int | None,
    initial_name: str,
    on_saved,
    config: dict[str, Any] | None = None,
) -> None:
    language = manifest["language"]
    new_bot = participant_index is None
    config_filename = (
        _next_config_filename(MULTI_PARTY_WORKSPACE_DIR)
        if new_bot
        else manifest["participants"][participant_index]["config"]
    )
    template_dir = os.path.join(MULTI_PARTY_TEMPLATE_DIR, language)
    template_config_path = os.path.join(template_dir, "config.yml")
    prompt_source = Path(template_dir) / "prompt_template1.txt"
    if config is None:
        try:
            with open(template_config_path, encoding="utf-8") as file:
                config = yaml.safe_load(file)
        except (OSError, yaml.YAMLError) as error:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_load_error").format(error=error),
                parent=parent,
            )
            return
    if not isinstance(config, dict) or not isinstance(config.get("blocks"), list):
        messagebox.showerror(
            gui_text("mp_title"), gui_text("mp_invalid_template"), parent=parent
        )
        return
    try:
        block = _bot_block(config)
    except StopIteration:
        messagebox.showerror(
            gui_text("mp_title"), gui_text("mp_invalid_template"), parent=parent
        )
        return

    if new_bot:
        prompt_filename = f"prompt_{os.path.splitext(config_filename)[0]}.txt"
        try:
            prompt_content = prompt_source.read_text(encoding="utf-8")
        except OSError as error:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_save_error").format(error=error),
                parent=parent,
            )
            return
        block["prompt_template"] = prompt_filename
    else:
        prompt_filename = block.get("prompt_template", "")
        if (
            not isinstance(prompt_filename, str)
            or os.path.basename(prompt_filename) != prompt_filename
            or not prompt_filename.endswith(".txt")
        ):
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_invalid_template"), parent=parent
            )
            return
        prompt_path = os.path.join(MULTI_PARTY_WORKSPACE_DIR, prompt_filename)
        try:
            with open(prompt_path, encoding="utf-8") as file:
                prompt_content = file.read()
        except OSError as error:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_load_error").format(error=error),
                parent=parent,
            )
            return

    multi_party = _multi_party_settings(block)
    strategy = multi_party.get("turn_taking_strategy")
    if strategy is None:
        strategy = ""
    strategy_labels = {
        "": gui_text("mp_strategy_none"),
        "after_all_other_speak": gui_text("mp_strategy_after_all"),
        "wait_n_turns": gui_text("mp_strategy_wait_n"),
    }
    if not isinstance(strategy, str) or strategy not in strategy_labels:
        messagebox.showerror(
            gui_text("mp_title"), gui_text("mp_invalid_template"), parent=parent
        )
        return

    dialog = tk.Toplevel(parent)
    dialog.title(gui_text("mp_bot_editor_title"))
    dialog.transient(parent)
    dialog.grab_set()

    scroll_frame = ttk.Frame(dialog)
    scroll_frame.pack(fill=tk.BOTH, expand=True)
    canvas = tk.Canvas(scroll_frame, highlightthickness=0)
    scrollbar = ttk.Scrollbar(scroll_frame, orient=tk.VERTICAL, command=canvas.yview)
    form = ttk.Frame(canvas, padding=(12, 12, 12, 4))
    form.bind(
        "<Configure>",
        lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
    )
    form_id = canvas.create_window((0, 0), window=form, anchor="nw")
    canvas.bind("<Configure>", lambda event: canvas.itemconfigure(form_id, width=event.width))
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

    name_var = tk.StringVar(value=initial_name)
    model_var = tk.StringVar(value=block.get("model", DEFAULT_MODEL))
    has_bot = any(participant["type"] == "bot" for participant in manifest["participants"])
    first_utterance_var = tk.StringVar(
        value=block.get("first_system_utterance", "")
        if not new_bot or not has_bot
        else ""
    )
    timeout_var = tk.StringVar(value=str(config.get("silence_timeout", 0)))
    turns_var = tk.StringVar(value=str(multi_party.get("turns_to_wait", 1)))
    silence_var = tk.StringVar(value=str(multi_party.get("silence", "")))
    required = multi_party.get("required_participants", [])
    selected_names = (
        {name for name in required if isinstance(name, str)}
        if isinstance(required, list) else set()
    )
    other_names = [
        item["name"] for index, item in enumerate(manifest["participants"])
        if index != participant_index
    ]
    known_names = set(other_names)
    if not new_bot:
        known_names.add(initial_name)
    missing_names = sorted(selected_names - known_names)
    # The self row maps to the name entered when the dialog is saved.
    choices = [None, *other_names, *missing_names]
    required_frame = ttk.Frame(form)
    required_list = tk.Listbox(
        required_frame, height=min(len(choices), 5), width=48,
        selectmode=tk.MULTIPLE, exportselection=False,
    )
    required_scrollbar = ttk.Scrollbar(
        required_frame, orient=tk.VERTICAL, command=required_list.yview
    )
    required_list.configure(yscrollcommand=required_scrollbar.set)
    required_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    required_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
    for index, choice in enumerate(choices):
        if choice is None:
            label = gui_text("mp_required_self")
            selected = not new_bot and initial_name in selected_names
        elif choice in known_names:
            label = choice
            selected = choice in selected_names
        else:
            label = gui_text("mp_required_unknown").format(name=choice)
            selected = True
        required_list.insert(tk.END, label)
        if selected:
            required_list.selection_set(index)

    prompt_text = scrolledtext.ScrolledText(
        form, height=9, width=56, wrap=tk.WORD, undo=True
    )
    prompt_text.insert("1.0", prompt_content)

    def load_default_prompt() -> None:
        try:
            default_prompt = prompt_source.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_load_error").format(error=error),
                parent=dialog,
            )
            return
        prompt_text.edit_separator()
        prompt_text.replace("1.0", "end-1c", default_prompt.rstrip("\n"))
        prompt_text.edit_separator()

    row = 0
    _add_labeled_entry(form, row, gui_text("mp_name"), name_var)
    row += 1
    _add_labeled_entry(form, row, gui_text("mp_model"), model_var)
    row += 1
    _add_labeled_entry(
        form, row, gui_text("mp_first_utterance"), first_utterance_var
    )
    row += 1
    _add_labeled_entry(form, row, gui_text("mp_silence_timeout"), timeout_var)
    row += 1
    _add_labeled_entry(form, row, gui_text("mp_silence"), silence_var)
    row += 1
    ttk.Label(form, text=gui_text("mp_turn_taking")).grid(
        row=row, column=0, sticky=tk.W, padx=4, pady=4
    )
    strategy_values = {
        label: value for value, label in strategy_labels.items()
    }
    strategy_display_var = tk.StringVar(
        value=strategy_labels[strategy]
    )
    strategy_box = ttk.Combobox(
        form,
        textvariable=strategy_display_var,
        values=tuple(strategy_values),
        state="readonly",
        width=34,
    )
    strategy_box.grid(row=row, column=1, sticky=tk.EW, padx=4, pady=4)
    row += 1
    turns_entry = _add_labeled_entry(form, row, gui_text("mp_turns_to_wait"), turns_var)

    def update_turns_entry(*_args) -> None:
        enabled = strategy_values.get(strategy_display_var.get()) == "wait_n_turns"
        turns_entry.configure(state="normal" if enabled else "disabled")

    strategy_display_var.trace_add("write", update_turns_entry)
    update_turns_entry()
    row += 1
    ttk.Label(form, text=gui_text("mp_required_participants"), wraplength=220).grid(
        row=row, column=0, sticky=tk.NW, padx=4, pady=4
    )
    required_frame.grid(row=row, column=1, sticky=tk.EW, padx=4, pady=4)
    row += 1
    ttk.Label(form, text=gui_text("mp_prompt")).grid(
        row=row, column=0, sticky=tk.NW, padx=4, pady=4
    )
    prompt_text.grid(row=row, column=1, sticky=tk.NSEW, padx=4, pady=4)
    form.rowconfigure(row, weight=1)
    row += 1
    ttk.Button(
        form, text=gui_text("mp_load_default_prompt"), command=load_default_prompt
    ).grid(row=row, column=1, sticky=tk.W, padx=4, pady=4)
    row += 1
    ttk.Label(
        form, text=gui_text("mp_prompt_variables"), wraplength=430,
    ).grid(row=row, column=1, sticky=tk.W, padx=4)
    row += 1
    form.columnconfigure(1, weight=1)

    def save() -> None:
        name = name_var.get().strip()
        if not name:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_name_required"), parent=dialog
            )
            return
        existing_names = _participant_names(manifest)
        if participant_index is not None:
            existing_names.discard(
                manifest["participants"][participant_index]["name"]
            )
        if name in existing_names:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_name_duplicate"), parent=dialog
            )
            return
        model = model_var.get().strip()
        prompt = prompt_text.get("1.0", "end-1c")
        if not model or not prompt.strip():
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_required_fields"), parent=dialog
            )
            return
        try:
            timeout = float(timeout_var.get().strip() or "0")
            if not math.isfinite(timeout) or timeout < 0:
                raise ValueError
            strategy = strategy_values[strategy_display_var.get()]
            turns_to_wait = 1
            if strategy == "wait_n_turns":
                turns_to_wait = int(turns_var.get().strip())
                if turns_to_wait < 1:
                    raise ValueError
        except ValueError:
            messagebox.showerror(
                gui_text("mp_title"), gui_text("mp_invalid_numbers"), parent=dialog
            )
            return
        selected = [choices[index] for index in required_list.curselection()]
        required_names = list(dict.fromkeys(name if item is None else item for item in selected))
        invalid_names = [
            item for item in required_names if item != name and item not in known_names
        ]
        if invalid_names:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_missing_required").format(bot=name, names=", ".join(invalid_names)),
                parent=dialog,
            )
            return

        updated_manifest = deepcopy(manifest)
        updated_config = deepcopy(config)
        updated_block = _bot_block(updated_config)
        updated_block["system_name"] = name
        updated_block["model"] = model
        updated_block["first_system_utterance"] = first_utterance_var.get().strip()
        updated_block["prompt_template"] = prompt_filename
        updated_config["silence_timeout"] = timeout
        stored_settings = updated_block.get("multi_party")
        if not isinstance(stored_settings, dict) and stored_settings is not True:
            updated_block["multi_party"] = {}
        updated_settings = _multi_party_settings(updated_block)
        updated_settings["silence"] = silence_var.get().strip()
        updated_settings.pop("turn_taking_strategy", None)
        updated_settings.pop("turns_to_wait", None)
        if strategy:
            updated_settings["turn_taking_strategy"] = strategy
            if strategy == "wait_n_turns":
                updated_settings["turns_to_wait"] = turns_to_wait
        updated_settings["required_participants"] = required_names

        try:
            configs = {config_filename: updated_config}
            if participant_index is None:
                updated_manifest["participants"].append(
                    {
                        "type": "bot",
                        "name": name,
                        "config": config_filename,
                    }
                )
            else:
                updated_manifest["participants"][participant_index]["name"] = name
                if initial_name != name:
                    configs = _required_participant_updates(
                        MULTI_PARTY_WORKSPACE_DIR, updated_manifest, initial_name, name,
                        edited_configs=configs,
                    )
            files: dict[str, str | dict[str, Any]] = {**configs}
            files[prompt_filename] = prompt if prompt.endswith("\n") else prompt + "\n"
            _write_settings(MULTI_PARTY_WORKSPACE_DIR, updated_manifest, files)
        except (OSError, yaml.YAMLError, ValueError) as error:
            messagebox.showerror(
                gui_text("mp_title"),
                gui_text("mp_save_error").format(error=error),
                parent=dialog,
            )
            return
        manifest.update(updated_manifest)
        on_saved()
        dialog.destroy()

    button_frame = ttk.Frame(dialog)
    button_frame.pack(side=tk.BOTTOM, before=scroll_frame, fill=tk.X, padx=12, pady=(0, 8))
    _editor_buttons(dialog, button_frame, save)
    dialog.update_idletasks()
    height = form.winfo_reqheight() + button_frame.winfo_reqheight() + 8
    child_position(parent, dialog, width=760, height=min(height, 640))


def _next_config_filename(workspace_dir: str) -> str:
    os.makedirs(workspace_dir, exist_ok=True)
    used = set(os.listdir(workspace_dir))
    index = 1
    while f"config{index}.yml" in used or f"prompt_config{index}.txt" in used:
        index += 1
    return f"config{index}.yml"


def _remove_bot_files(
    workspace_dir: str,
    participant: dict[str, Any],
    remaining_participants: list[dict[str, Any]],
) -> None:
    config_path = os.path.join(workspace_dir, participant["config"])
    config = _load_bot_config(workspace_dir, participant)
    prompt_filename = _bot_block(config).get("prompt_template")
    prompt_is_referenced = False
    for remaining in remaining_participants:
        if remaining["type"] == "bot":
            remaining_config = _load_bot_config(workspace_dir, remaining)
            if _bot_block(remaining_config).get("prompt_template") == prompt_filename:
                prompt_is_referenced = True
                break
    if (
        not prompt_is_referenced
        and isinstance(prompt_filename, str)
        and os.path.basename(prompt_filename) == prompt_filename
        and prompt_filename.endswith(".txt")
    ):
        prompt_path = os.path.join(workspace_dir, prompt_filename)
        if os.path.isfile(prompt_path):
            os.unlink(prompt_path)
    if os.path.isfile(config_path):
        os.unlink(config_path)


def _add_labeled_entry(
    parent: tk.Misc,
    row: int,
    label: str,
    variable: tk.StringVar,
) -> ttk.Entry:
    ttk.Label(parent, text=label).grid(
        row=row, column=0, sticky=tk.W, padx=4, pady=4
    )
    entry = ttk.Entry(parent, textvariable=variable)
    entry.grid(row=row, column=1, sticky=tk.EW, padx=4, pady=4)
    return entry


def _editor_buttons(parent: tk.Misc, frame: ttk.Frame, save) -> None:
    ttk.Button(
        frame,
        text=gui_text("btn_cancel"),
        command=parent.destroy,
    ).pack(side=tk.RIGHT, padx=4)
    ttk.Button(
        frame,
        text=gui_text("btn_ok"),
        command=save,
    ).pack(side=tk.RIGHT, padx=4)
