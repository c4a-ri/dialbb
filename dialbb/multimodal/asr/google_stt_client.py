from collections.abc import Iterable, Iterator
from datetime import timedelta
from itertools import chain
import threading
import time
from queue import Queue
from threading import Event

from google.api_core.exceptions import GoogleAPICallError, RetryError
from google.auth import default as google_auth_default
from google.auth.exceptions import GoogleAuthError
from google.cloud import speech_v2
from google.cloud.speech_v2.types import cloud_speech

from dialbb.util.logger import get_logger
from .audio_input import WebSocketAudioInput
from ..main.messages import RecognitionEvent, RecognitionEventType

logger = get_logger(__name__)

# 発話区間イベントを使用する場合の v2 の音声リクエスト上限。
MAX_AUDIO_REQUEST_BYTES = 15_360


class GoogleStreamingSttClient:
    """Google Cloud Speech-to-Text v2 streaming adapter."""

    def __init__(self, sample_rate: int = 16000, language_code: str = "ja-JP") -> None:
        self.sample_rate = sample_rate
        self.language_code = language_code
        credentials, project_id = google_auth_default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        if not project_id:
            raise GoogleAuthError(
                "Google Cloud Speech-to-Text v2 requires a project ID. Set GOOGLE_CLOUD_PROJECT."
            )
        self.client = speech_v2.SpeechClient(credentials=credentials)
        self.recognizer = self.client.recognizer_path(project_id, "global", "_")

    def stream(self, audio_chunks: Iterable[bytes]) -> Iterator[RecognitionEvent]:
        streaming_config = cloud_speech.StreamingRecognitionConfig(
            config=cloud_speech.RecognitionConfig(
                explicit_decoding_config=cloud_speech.ExplicitDecodingConfig(
                    encoding=cloud_speech.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
                    sample_rate_hertz=self.sample_rate,
                    audio_channel_count=1,
                ),
                language_codes=[self.language_code],
                model="long",
            ),
            streaming_features=cloud_speech.StreamingRecognitionFeatures(
                interim_results=True,
                enable_voice_activity_events=True,
            ),
        )

        worker_name = threading.current_thread().name
        stream_started_at = time.monotonic()

        def log_timing(stage: str, audio_offset: timedelta | None = None) -> None:
            logger.info(
                "[STT][timing] %s thread=%s elapsed_ms=%.1f audio_offset_ms=%s",
                stage,
                worker_name,
                (time.monotonic() - stream_started_at) * 1000,
                None if audio_offset is None else round(audio_offset.total_seconds() * 1000, 1),
            )

        def _requests() -> Iterator[cloud_speech.StreamingRecognizeRequest]:
            yield cloud_speech.StreamingRecognizeRequest(
                recognizer=self.recognizer,
                streaming_config=streaming_config,
            )
            first_audio = True
            for chunk in audio_chunks:
                for offset in range(0, len(chunk), MAX_AUDIO_REQUEST_BYTES):
                    request = cloud_speech.StreamingRecognizeRequest(
                        audio=chunk[offset:offset + MAX_AUDIO_REQUEST_BYTES],
                    )
                    if first_audio:
                        log_timing("first_audio_request")
                        first_audio = False
                    yield request

        try:
            # STT ストリーミングAPIを開始し、音声チャンク列から認識結果ストリームを取得する。
            log_timing("stream_start")
            responses = self.client.streaming_recognize(requests=_requests())
        except (GoogleAPICallError, RetryError, OSError) as exc:
            # API 呼び出し失敗は ERROR イベントに変換して上位へ返す。
            yield RecognitionEvent(
                event_type=RecognitionEventType.ERROR,
                text=str(exc),
                raw=exc,
            )
            return

        speech_event_type = cloud_speech.StreamingRecognizeResponse.SpeechEventType
        first_partial_logged = False
        for response in responses:
            # 音声区間イベント（発話開始/終了）を Main へ通知する。
            if response.speech_event_type == speech_event_type.SPEECH_ACTIVITY_BEGIN:
                log_timing("speech_started", response.speech_event_offset)
                first_partial_logged = False
                yield RecognitionEvent(event_type=RecognitionEventType.SPEECH_STARTED, raw=response)
            elif response.speech_event_type == speech_event_type.SPEECH_ACTIVITY_END:
                log_timing("speech_ended", response.speech_event_offset)
                yield RecognitionEvent(event_type=RecognitionEventType.SPEECH_ENDED, raw=response)

            # v2 は確定区間の後ろに複数の連続する中間区間を返すことがある。
            partial_transcripts = []
            for result in response.results:
                if not result.alternatives:
                    continue
                logger.debug("[STT] result.is_final=%s, alternatives=%s", result.is_final, result.alternatives)
                alternative = result.alternatives[0]
                if result.is_final:
                    log_timing("final_transcript", result.result_end_offset)
                    yield RecognitionEvent(
                        event_type=RecognitionEventType.FINAL_TRANSCRIPT,
                        text=alternative.transcript,
                        confidence=alternative.confidence,
                        raw=response,
                    )
                else:
                    partial_transcripts.append(alternative.transcript)

            if partial_transcripts:
                text = "".join(partial_transcripts)
                if not first_partial_logged and text.strip():
                    log_timing("first_partial_transcript")
                    first_partial_logged = True
                yield RecognitionEvent(
                    event_type=RecognitionEventType.PARTIAL_TRANSCRIPT,
                    text=text,
                    raw=response,
                )


def run_stt_worker(
    stt_event_queue: "Queue[RecognitionEvent]",
    stop_event: Event,
    listening_enabled_event: Event | None = None,
    sample_rate: int = 16000,
    language_code: str = "ja-JP",
    audio_chunk_queue: "Queue[bytes | None] | None" = None,
) -> None:
    """Speech activity detection + STT worker thread.

    audio_chunk_queue が指定された場合は WebSocket 経由で受信した音声を STT に流す。
    未指定の場合は処理を開始しない。
    """
    logger.info(
        "[STT] worker start: thread=%s mode=%s",
        threading.current_thread().name,
        "websocket" if audio_chunk_queue is not None else "disabled",
    )
    try:
        client_started_at = time.monotonic()
        try:
            recognizer = GoogleStreamingSttClient(
                sample_rate=sample_rate,
                language_code=language_code,
            )
        except (GoogleAPICallError, RetryError, GoogleAuthError, OSError) as exc:
            stt_event_queue.put(
                RecognitionEvent(
                    event_type=RecognitionEventType.ERROR,
                    text=str(exc),
                    raw=exc,
                )
            )
            return
        logger.info(
            "[STT][timing] client_ready thread=%s init_ms=%.1f",
            threading.current_thread().name,
            (time.monotonic() - client_started_at) * 1000,
        )

        # --- WebSocket 音声モード（クライアントから音声チャンクを受信） ---
        if audio_chunk_queue is not None:
            import queue as _q
            while not stop_event.is_set():
                if listening_enabled_event and not listening_enabled_event.is_set():
                    time.sleep(0.1)
                    continue
                # 新セッション開始前にキューの古いデータを消去
                while not audio_chunk_queue.empty():
                    try:
                        audio_chunk_queue.get_nowait()
                    except _q.Empty:
                        break
                logger.info("[STT] WebSocket audio mode: waiting for audio chunks...")
                ws_audio = WebSocketAudioInput(audio_chunk_queue, listening_enabled_event, stop_event)
                try:
                    first_chunk = None
                    while not stop_event.is_set():
                        if listening_enabled_event and not listening_enabled_event.is_set():
                            break
                        try:
                            first_chunk = audio_chunk_queue.get(timeout=0.1)
                            break
                        except _q.Empty:
                            continue

                    if first_chunk is None:
                        continue

                    for recognition_event in recognizer.stream(chain((first_chunk,), ws_audio.chunks())):
                        if stop_event.is_set():
                            break
                        if listening_enabled_event and not listening_enabled_event.is_set():
                            break
                        stt_event_queue.put(recognition_event)
                except (GoogleAPICallError, RetryError, OSError) as exc:
                    if stop_event.is_set():
                        break
                    logger.warning("[STT] WS接続エラー(リトライ): %s", exc)
                    time.sleep(1.0)
                except (RuntimeError, ValueError, TypeError) as exc:
                    stt_event_queue.put(
                        RecognitionEvent(
                            event_type=RecognitionEventType.ERROR,
                            text=f"Unexpected STT error: {exc}",
                            raw=exc,
                        )
                    )
                    break
            return
    finally:
        logger.info(
            "[STT] worker exit: thread=%s stop_event=%s",
            threading.current_thread().name,
            stop_event.is_set(),
        )
