import io
import os
import sys
import threading
from contextlib import redirect_stdout
from queue import Empty, Queue
from threading import Event
from typing import Any

from dialbb.util.logger import configure_dialbb_logging, get_logger
from dialbb.main import DialogueProcessor
from .messages import DialbbRequest, DialbbResponse


logger = get_logger(__name__)
DEFAULT_DIALBB_USER_ID = "mm-client"


class _TeeStdout:
    def __init__(self, primary: Any, secondary: io.StringIO) -> None:
        self._primary = primary
        self._secondary = secondary

    def write(self, data: str) -> int:
        self._primary.write(data)
        self._secondary.write(data)
        return len(data)

    def flush(self) -> None:
        self._primary.flush()
        self._secondary.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._primary, name)


def run_dialbb_worker(
    dialbb_request_queue: "Queue[DialbbRequest]",
    dialbb_response_queue: "Queue[DialbbResponse]",
    stop_event: Event,
    initial_session_id: str | None = None,
    config_file: str | None = None,
    user_id: str = DEFAULT_DIALBB_USER_ID,
    error_queue: "Queue[str] | None" = None,
) -> None:
    """DialBB client worker thread.
    """
    try:
        logger.info("[Dialbb] worker start: thread=%s", threading.current_thread().name)
        resolved_config = config_file or os.getenv("DIALBB_CONFIG")
        if not resolved_config:
            msg = "DIALBB_CONFIG が未設定です。config_file または環境変数を設定してください。"
            if error_queue is not None:
                error_queue.put(msg)
            raise ValueError(msg)

        logger.info("[Dialbb] DialogueProcessor 初期化")
        logger.debug("[Dialbb] config=%s", resolved_config)
        captured = io.StringIO()
        tee_stdout = _TeeStdout(sys.stdout, captured)
        try:
            # stdout を画面に流しつつ初期化エラーメッセージを捕捉する。
            with redirect_stdout(tee_stdout):
                dialogue_processor = DialogueProcessor(resolved_config)
        except (ValueError, RuntimeError, OSError) as exc:
            configure_dialbb_logging()
            output = captured.getvalue().strip()
            # dialbb は sys.exit()（SystemExit）で終了するため stdout に出力されたメッセージを優先する。
            # "Encountered an error" を含む行だけ抽出してユーザへ見せる。
            error_lines = [
                line.strip()
                for line in output.splitlines()
                if "encountered an error" in line.lower() or "error" in line.lower()
            ]
            msg = "\n".join(error_lines) if error_lines else (output or str(exc) or type(exc).__name__)
            logger.error("[Dialbb] 初期化エラー: %s", msg)
            if error_queue is not None:
                error_queue.put(msg)
            return
        configure_dialbb_logging()
        # 初回セッション ID は引数で差し込める（テスト用）。通常は None でよい。
        active_session_id = (initial_session_id or "").strip() or None

        while not stop_event.is_set():
            try:
                # Main からの問い合わせを待ち受ける。
                request = dialbb_request_queue.get(timeout=0.1)
            except Empty:
                continue

            if request.cancel_event.is_set():
                continue
            if not request.is_initial and not active_session_id:
                logger.warning("[Dialbb] request ignored before initialization")
                continue
            payload = _build_initial_request(user_id) if request.is_initial else {
                "session_id": active_session_id, "user_id": user_id,
                "user_utterance": request.user_text,
            }
            if request.aux_data:
                # Keep spoken_string nested, as required by history correction.
                payload.update({key: value for key, value in request.aux_data.items() if key != "spoken_string"})
                payload["aux_data"] = dict(request.aux_data)
            stream = None
            try:
                response = dialogue_processor.process(
                    payload, initial=request.is_initial, cancel_event=request.cancel_event)
                active_session_id = str(response.get("session_id") or active_session_id or "")
                if not active_session_id:
                    raise ValueError("DialBB response has no session_id")
                response_aux = response.get("aux_data") or {}
                stream = response_aux.get("system_utterance_stream")
                source = "initial" if request.is_initial else request.source
                common = dict(session_id=active_session_id, source=source,
                              response_id=request.response_id, cancel_event=request.cancel_event)
                if stream is not None:
                    try:
                        for text in stream:
                            if stop_event.is_set():
                                request.cancel_event.set()
                            if request.cancel_event.is_set():
                                break
                            logger.debug("[Dialbb Client] Dialbb responses : %s", text)
                            dialbb_response_queue.put(DialbbResponse(
                                system_text=text, event_type="text", **common))
                    finally:
                        stream.close()
                    if not request.cancel_event.is_set() and not stop_event.is_set():
                        dialbb_response_queue.put(DialbbResponse(
                            system_text=response["system_utterance"],
                            aux_data=dict(response.get("aux_data") or {}),
                            is_final=bool(response.get("final", False)),
                            event_type="completed", **common))
                elif not request.cancel_event.is_set() and not stop_event.is_set():
                    text = str(response.get("system_utterance") or "").strip()
                    dialbb_response_queue.put(DialbbResponse(
                        system_text=text, aux_data=dict(response_aux),
                        is_final=bool(response.get("final", False)), **common))
            except Exception:
                logger.exception("[Dialbb] response generation failed")
                if not request.cancel_event.is_set() and not stop_event.is_set():
                    dialbb_response_queue.put(DialbbResponse(
                        session_id=active_session_id or "", system_text="応答の生成中にエラーが発生しました。",
                        event_type="error", source=request.source, response_id=request.response_id,
                        cancel_event=request.cancel_event))
    finally:
        logger.info(
            "[Dialbb] worker exit: thread=%s stop_event=%s",
            threading.current_thread().name,
            stop_event.is_set(),
        )


def _build_initial_request(user_id: str) -> dict[str, Any]:
    # 対話開始時は新規セッションを作るため user_id のみ渡す。
    return {"user_id": user_id}
