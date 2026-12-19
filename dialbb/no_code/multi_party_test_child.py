"""Run the existing multi-party components under the no-code test launcher."""

import argparse
import json
import os
from pathlib import Path
import sys
from threading import Thread


def _watch_parent():
    # The pipe reaches EOF on Stop or when the GUI exits. This also works when a
    # Windows virtualenv launcher has a separate interpreter process.
    os.read(sys.stdin.fileno(), 1)
    os._exit(0)


def _run_hub():
    from dialbb.lib.multi_party.hub import Hub
    from werkzeug.serving import make_server

    parser = argparse.ArgumentParser()
    parser.add_argument("log_dir", type=Path)
    parser.add_argument("--max-turns", type=int)
    args = parser.parse_args()
    roster = json.loads((args.log_dir / "participants.json").read_text(encoding="utf-8"))
    names = set(roster["enabled"])
    status_path = args.log_dir / "status.jsonl"

    def report(event, **data):
        with status_path.open("a", encoding="utf-8") as status:
            status.write(json.dumps({"event": event, **data}) + "\n")

    class TestHub(Hub):
        """Limit the local roster and report the existing hub's lifecycle."""

        def join(self, sid, data):
            name = data.get("speaker")
            if not isinstance(name, str) or name not in names:
                return {"error": "participant is not registered for this test"}
            with self.lock:
                already_joined = sid in self.joined
                result = super().join(sid, data)
                if result.get("ok") and not already_joined:
                    report("joined", speaker=name)
                return result

        def disconnect(self, sid, reason=None):
            with self.lock:
                name = self.joined.get(sid)
                super().disconnect(sid, reason)
                if name is not None:
                    report("left", speaker=name)

        def _send_final_utterance(self, message):
            report("ended")
            super()._send_final_utterance(message)

    hub = TestHub(max_turns=args.max_turns)
    with make_server("127.0.0.1", 0, hub.app, threaded=True) as server:
        server.log_startup()
        report("ready", port=server.server_port)
        if args.max_turns is not None:
            hub.sio.start_background_task(hub.shutdown_at_turn_limit, server)
        server.serve_forever()


def _run_user():
    import socketio
    from PySide6.QtWidgets import QApplication
    from dialbb.lib.multi_party.user_spoke_gui import UserSpokeWindow

    parser = argparse.ArgumentParser()
    parser.add_argument("--hub-url", required=True)
    parser.add_argument("my_name")
    args = parser.parse_args()
    app = QApplication([])
    sio = socketio.Client(reconnection=False)
    window = UserSpokeWindow(sio, args.my_name)
    try:
        sio.connect(args.hub_url)
        window.show()
        window.entry.setFocus()
        window.join()
        return app.exec()
    finally:
        if sio.connected:
            sio.disconnect()


def _run_bot():
    import yaml
    from dialbb.lib.multi_party.dialbb_spoke import DialBBSpoke
    from dialbb.main import DialogueProcessor

    parser = argparse.ArgumentParser()
    parser.add_argument("--hub-url", required=True)
    parser.add_argument("--roster", type=Path, required=True)
    parser.add_argument("config_file")
    parser.add_argument("my_name")
    args = parser.parse_args()
    roster = json.loads(args.roster.read_text(encoding="utf-8"))
    disabled = roster["disabled"]
    with open(args.config_file, encoding="utf-8") as file:
        config = yaml.safe_load(file)
    overrides = {"my_name": args.my_name}
    if disabled:
        for block in config["blocks"]:
            if not isinstance(block, dict) or not str(block.get("block_class", "")).endswith(
                ".LLMDialogue"
            ):
                continue
            multi_party = block.get("multi_party")
            settings = block if multi_party is True else multi_party
            required = settings.get("required_participants") if isinstance(settings, dict) else None
            if isinstance(required, list):
                enabled = [name for name in required if name not in disabled]
                if enabled != required:
                    settings["required_participants"] = enabled
                    overrides["blocks"] = config["blocks"]

    # The original configuration path still resolves relative prompt files.
    processor = DialogueProcessor(args.config_file, overrides)
    spoke = DialBBSpoke(processor, args.my_name, silence_timeout=config.get("silence_timeout", 0))
    try:
        spoke.connect(args.hub_url, background=True)
        spoke.sio.wait()
        return int(spoke.error is not None)
    finally:
        spoke.close()


def main():
    module = sys.argv[1]
    if module not in {"hub", "dialbb_spoke", "user_spoke_gui"}:
        raise SystemExit(f"Unknown multi-party module: {module}")
    del sys.argv[1]
    Thread(target=_watch_parent, daemon=True).start()
    if module == "hub":
        _run_hub()
    elif module == "user_spoke_gui":
        return _run_user()
    else:
        return _run_bot()


if __name__ == "__main__":
    raise SystemExit(main())
