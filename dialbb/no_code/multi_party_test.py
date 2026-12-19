"""Supervise a local multi-party test without blocking the settings window."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def enabled_participants(participants):
    return [participant for participant in participants if participant.get("enabled", True)]


class MultiPartyTest:
    def __init__(self, workspace, participants, max_turns):
        self.participants = enabled_participants(participants)
        if not self.participants:
            raise ValueError("No participants are enabled for the test.")
        self.state = "starting"
        self.error = ""
        self._joined = set()
        self._left = []
        self._hub_url = None
        self._status_offset = 0
        self._spokes = {}
        self._deadline = time.monotonic() + 15
        self._result = "stopped"

        self._workspace = Path(workspace).resolve()
        logs = self._workspace / "test_logs"
        logs.mkdir(parents=True, exist_ok=True)
        self.log_dir = Path(tempfile.mkdtemp(prefix="run-", dir=logs))
        self.hub_log = self.log_dir / "hub.log"
        self.spoke_logs = {
            participant["name"]: self.log_dir / f"participant-{index}.log"
            for index, participant in enumerate(self.participants, 1)
        }
        self._roster_path = self.log_dir / "participants.json"
        self._roster_path.write_text(json.dumps({
            "enabled": list(self.spoke_logs),
            "disabled": [
                participant["name"] for participant in participants
                if not participant.get("enabled", True)
            ],
        }), encoding="utf-8")
        arguments = [str(self.log_dir)]
        if max_turns is not None:
            arguments.extend(["--max-turns", str(max_turns)])
        self._hub = self._launch("hub", arguments, self.hub_log)

    @property
    def active(self):
        return self.state not in {"finished", "stopped", "failed", "participant_left"}

    @property
    def missing(self):
        return [name for name in self.spoke_logs if name not in self._joined]

    def _launch(self, module, arguments, log_path):
        command = [
            sys.executable, "-u", "-m", "dialbb.no_code.multi_party_test_child", module, *arguments
        ]
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        with log_path.open("wb") as log:
            return subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                env=env, creationflags=flags,
            )

    def _start_spoke(self, participant):
        name = participant["name"]
        arguments = ["--hub-url", self._hub_url]
        if participant["type"] == "bot":
            module = "dialbb_spoke"
            arguments.extend([
                "--roster", str(self._roster_path), "--",
                str(self._workspace / participant["config"]),
            ])
        else:
            module = "user_spoke_gui"
            arguments.append("--")
        arguments.append(name)
        self._spokes[name] = self._launch(module, arguments, self.spoke_logs[name])

    def _read_status(self):
        path = self.log_dir / "status.jsonl"
        try:
            status = path.open("rb")
        except FileNotFoundError:
            return
        with status:
            status.seek(self._status_offset)
            while line := status.readline():
                if not line.endswith(b"\n"):
                    break
                self._status_offset = status.tell()
                data = json.loads(line)
                event = data["event"]
                if event == "ready":
                    self._hub_url = f"http://127.0.0.1:{data['port']}"
                    self.state = "waiting"
                    self._deadline = time.monotonic() + 120
                elif event == "joined":
                    self._joined.add(data["speaker"])
                    if not self.missing:
                        self.state = "running"
                elif event == "left":
                    self._joined.discard(data["speaker"])
                    self._left.append(data["speaker"])
                elif event == "ended":
                    self.state = "finishing"
                    self._deadline = time.monotonic() + 6

    def poll(self):
        """Refresh the state and reap exited children. Call periodically from the GUI."""
        if not self.active:
            return
        if self.state == "stopping":
            self._poll_stop()
            return

        try:
            self._poll_running()
        except (OSError, ValueError) as error:
            self._fail(str(error))

    def _poll_running(self):
        self._read_status()
        if self.state == "finishing":
            if (all(process.poll() is not None for process in self._processes())
                    or time.monotonic() >= self._deadline):
                self.stop("finished")
            return

        hub_code = self._hub.poll()
        if hub_code is not None:
            # The final status can be written between the preceding read and the exit.
            self._read_status()
            if self.state != "finishing":
                self._fail(f"Hub (exit {hub_code})")
            return
        if self.state in {"starting", "waiting"} and time.monotonic() >= self._deadline:
            self._fail()
            return
        if self.state == "waiting" and not self._spokes:
            for participant in self.participants:
                try:
                    self._start_spoke(participant)
                except OSError as error:
                    self._fail(f"{participant['name']} ({error})")
                    return

        for name, process in self._spokes.items():
            code = process.poll()
            if code is None:
                continue
            self._read_status()
            if self.state == "finishing":
                return
            if code != 0 or name not in self._left:
                self._fail(f"{name} (exit {code})")
                return
        if self._left:
            self.error = self._left[0]
            self.stop("participant_left")

    def _processes(self):
        return (self._hub, *self._spokes.values())

    def _fail(self, detail=""):
        stage = self.state
        self.error = detail
        if not detail:
            self.error = "Hub" if stage == "starting" else ", ".join(self.missing)
        self.stop("failed")

    def stop(self, result="stopped"):
        if not self.active or self.state == "stopping":
            return
        self._result = result
        self.state = "stopping"
        for process in self._processes():
            process.stdin.close()
        self._deadline = time.monotonic() + 2
        self._poll_stop()

    def _poll_stop(self):
        remaining = [process for process in self._processes() if process.poll() is None]
        if not remaining:
            self.state = self._result
        elif time.monotonic() >= self._deadline:
            for process in remaining:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            self._deadline = time.monotonic() + 2
