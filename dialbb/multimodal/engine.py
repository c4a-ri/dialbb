"""
mm_client Engine
Multi-session dialogue engine management.
"""
from datetime import datetime
from contextlib import closing
import io
import json
from pathlib import Path
import time
import queue
import threading
import uuid
import wave
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Callable, cast

from dialbb.util.logger import get_logger
from .core import CoreDialogueEngine, DialogueEvent
from .playback import get_spoken_string, get_stream_spoken_string
from .asr.google_stt_client import run_stt_worker
from .main.dialbb_client import run_dialbb_worker
from .main.messages import TtsPlaybackEvent
from .tts.speech_synthesizer import run_tts_worker, split_tts_segments

logger = get_logger(__name__)


@dataclass
class Settings:
    config_file: str = ""
    config: dict[str, object] | None = None
    cycle: float = 0.1
    user_timeout: float = 10.0
    response_delay: float = 0.0
    stop_at_barge_in: bool = True
    system_barge_in_ratio: float = 0.0
    tts_voice_name: str | None = None
    tts_speaking_rate: float = 1.0
    sample_rate: int = 16000
    language_code: str = "ja-JP"
    audio_logging: bool = False


@dataclass
class DialogueSession:
    """Session state container."""
    session_id: str
    engine: CoreDialogueEngine
    # Queues
    stt_event_queue: "queue.Queue" = field(default_factory=queue.Queue)
    dialbb_request_queue: "queue.Queue" = field(default_factory=queue.Queue)
    dialbb_response_queue: "queue.Queue" = field(default_factory=queue.Queue)
    tts_request_queue: "queue.Queue" = field(default_factory=queue.Queue)
    tts_result_queue: "queue.Queue" = field(default_factory=queue.Queue)
    tts_playback_event_queue: "queue.Queue" = field(default_factory=queue.Queue)
    tts_cancel_queue: "queue.Queue" = field(default_factory=queue.Queue)
    command_queue: "queue.Queue" = field(default_factory=queue.Queue)
    # WebSocket audio input queue for forwarding client PCM16 chunks to STT.
    audio_chunk_queue: "queue.Queue" = field(default_factory=queue.Queue)
    # Event controls
    stop_event: threading.Event = field(default_factory=threading.Event)
    conversation_active_event: threading.Event = field(default_factory=threading.Event)
    stt_enabled_event: threading.Event = field(default_factory=threading.Event)
    audio_user_buffer: list["AudioChunk"] = field(default_factory=list)
    audio_log_queue: "queue.Queue[AudioLogEntry | None]" = field(default_factory=queue.Queue)
    audio_log_sequence: int = 0
    audio_lock: threading.Lock = field(default_factory=threading.Lock)
    tts_state_lock: threading.Condition = field(
        default_factory=lambda: threading.Condition(threading.Lock())
    )
    current_tts_utterance_id: int = 0
    current_tts_text: str = ""
    current_tts_total_segments: int = 0
    current_tts_generation_complete: bool = True
    current_tts_streaming: bool = False
    current_tts_sent_texts: list[str] = field(default_factory=list)
    current_tts_completion_notified: bool = False
    current_tts_played_segments: set[int] = field(default_factory=set)
    pending_tts_aux_data: dict[str, Any] = field(default_factory=dict)
    system_speaking: bool = False
    # Worker threads
    workers: list = field(default_factory=list)
    # Status flags
    is_active: bool = False
    tts_cancel_requested: bool = False


@dataclass
class AudioLogEntry:
    sequence: int
    timestamp_ns: int
    start_timestamp_ns: int
    end_timestamp_ns: int
    logged_at_ns: int
    source: str
    audio_format: str
    audio_bytes: bytes
    transcript: str | None = None
    sample_rate: int | None = None
    utterance_id: int | None = None
    segment_index: int | None = None
    segment_count: int | None = None


@dataclass
class AudioChunk:
    timestamp_ns: int
    audio_bytes: bytes


class DialogueEngineManager:
    """Manager for a multi-session dialogue engine."""

    def __init__(
        self,
        settings: Settings,
        event_callback: Optional[Callable[[str, DialogueEvent], Any]] = None,
        tts_audio_callback: Optional[Callable[[str, int, int, int, bytes, str], bool]] = None,
        tts_stop_callback: Optional[Callable[[str, str, int], None]] = None,
    ) -> None:

        self._settings = settings
        self.sessions: dict[str, DialogueSession] = {}
        self.event_callback = event_callback
        self.tts_audio_callback = tts_audio_callback
        self.tts_stop_callback = tts_stop_callback
        self._lock = threading.Lock()

    @staticmethod
    def _split_tts_segments(text: str) -> list[str]:
        return split_tts_segments(text)

    def create_session(self) -> str:
        """Create a new session and return its session_id."""
        session_id = str(uuid.uuid4())
        with self._lock:
            engine = CoreDialogueEngine()
            callback = self.event_callback
            if callback is not None:
                engine.set_event_callback(
                    lambda event: callback(session_id, event)
                )
            session = DialogueSession(
                session_id=session_id,
                engine=engine,
            )
            self.sessions[session_id] = session
            logger.info("[ENGINE] session created: %s", session_id)
        return session_id

    def start_session(self, session_id: str, settings: Settings) -> bool:
        """Start a session and launch its workers."""
        with self._lock:
            session = self.sessions.get(session_id)
            if not session:
                logger.error("[ENGINE] can't find the session: %s", session_id)
                return False

            if session.is_active:
                logger.warning("[ENGINE] the session is already invoked: %s", session_id)
                return False

            with session.tts_state_lock:
                session.tts_cancel_requested = False
                session.system_speaking = False
                session.current_tts_text = ""
                session.current_tts_total_segments = 0
                session.current_tts_played_segments.clear()
            with session.audio_lock:
                session.audio_user_buffer.clear()
                session.audio_log_queue = queue.Queue()
                session.audio_log_sequence = 0
            # Start workers.
            workers = self._start_workers(session, settings)
            session.workers = workers
            session.is_active = True
            logger.info("[ENGINE] session started: %s", session_id)

        # Send the start command.
        session.command_queue.put("start")
        return True

    def _start_workers(self, session: DialogueSession, settings: Settings) -> list:
        """Start worker threads for a session."""
        # Forward WebSocket audio input to STT.
        stt_audio_q = session.audio_chunk_queue
        # Send TTS audio back through the callback.
        tts_audio_cb = None
        if self.tts_audio_callback:
            _cb = self.tts_audio_callback
            _sid = session.session_id
            tts_audio_cb = lambda utterance_id, segment_index, segment_count, audio_bytes, text: _cb(  # noqa: E731
                _sid,
                utterance_id,
                segment_index,
                segment_count,
                audio_bytes,
                text,
            )
        workers = [
            # STT worker
            threading.Thread(
                target=run_stt_worker,
                kwargs={
                    "stt_event_queue": session.stt_event_queue,
                    "stop_event": session.stop_event,
                    "listening_enabled_event": session.stt_enabled_event,
                    "sample_rate": settings.sample_rate,
                    "language_code": settings.language_code,
                    "audio_chunk_queue": stt_audio_q,
                },
                name=f"stt-worker-{session.session_id[:8]}",
                daemon=False,
            ),
            # DialBB worker
            threading.Thread(
                target=run_dialbb_worker,
                kwargs={
                    "dialbb_request_queue": session.dialbb_request_queue,
                    "dialbb_response_queue": session.dialbb_response_queue,
                    "stop_event": session.stop_event,
                    "config_file": settings.config_file,
                    "error_queue": queue.Queue(),  # Error queue is handled separately.
                },
                name=f"dialbb-worker-{session.session_id[:8]}",
                daemon=False,
            ),
            # TTS worker
            threading.Thread(
                target=run_tts_worker,
                kwargs={
                    "tts_request_queue": session.tts_request_queue,
                    "tts_result_queue": session.tts_result_queue,
                    "stop_event": session.stop_event,
                    "conversation_active_event": session.conversation_active_event,
                    "tts_cancel_queue": session.tts_cancel_queue,
                    "cancel_state_clear_callback": self.clear_tts_cancel_requested,
                    "audio_segment_send_callback": tts_audio_cb,
                    "language_code": settings.language_code,
                    "voice_name": settings.tts_voice_name,
                    "speaking_rate": settings.tts_speaking_rate,
                },
                name=f"tts-worker-{session.session_id[:8]}",
                daemon=False,
            ),
            # Core engine worker
            threading.Thread(
                target=session.engine.run,
                kwargs={
                    "stt_event_queue": session.stt_event_queue,
                    "dialbb_request_queue": session.dialbb_request_queue,
                    "dialbb_response_queue": session.dialbb_response_queue,
                    "tts_request_queue": session.tts_request_queue,
                    "tts_result_queue": session.tts_result_queue,
                    "tts_playback_event_queue": session.tts_playback_event_queue,
                    "conversation_active_event": session.conversation_active_event,
                    "stt_enabled_event": session.stt_enabled_event,
                    "stop_event": session.stop_event,
                    "command_queue": session.command_queue,
                    "tts_cancel_queue": session.tts_cancel_queue,
                    "set_tts_cancel_requested": lambda requested, sid=session.session_id: self.set_tts_cancel_requested(sid, requested),
                    "loop_period": settings.cycle,
                    "max_user_wait_time": settings.user_timeout,
                    "stop_at_barge_in": settings.stop_at_barge_in,
                    "system_barge_in_ratio": settings.system_barge_in_ratio,
                    "response_delay": settings.response_delay,
                },
                name=f"core-engine-{session.session_id[:8]}",
                daemon=False,
            ),
        ]
        if settings.audio_logging:
            workers.insert(3, self._build_audio_log_worker(session))
        for worker in workers:
            worker.start()
        return workers

    def _build_audio_log_worker(self, session: DialogueSession) -> threading.Thread:
        def _run() -> None:
            logger.info("[ENGINE] audio log worker start: session=%s", session.session_id)
            try:
                while not session.stop_event.is_set() or not session.audio_log_queue.empty():
                    try:
                        entry = session.audio_log_queue.get(timeout=0.1)
                    except queue.Empty:
                        continue

                    if entry is None:
                        continue

                    self._save_audio_log_entry(session, entry)
            finally:
                logger.info("[ENGINE] audio log worker exit: session=%s", session.session_id)

        return threading.Thread(
            target=_run,
            name=f"audio-log-worker-{session.session_id[:8]}",
            daemon=False,
        )

    def stop_session(self, session_id: str) -> bool:
        """Stop a session."""
        with self._lock:
            session = self.sessions.get(session_id)
            if not session:
                logger.error("[ENGINE] the session can't be found: %s", session_id)
                return False

            if not session.is_active:
                logger.warning("[ENGINE] the session has already stopped: %s", session_id)
                return False

            logger.info("[ENGINE] stoping session: %s", session_id)
            logger.info("[ENGINE] stopping workers: %s", [worker.name for worker in session.workers])
            # Send the end command.
            session.command_queue.put("end")
            session.engine.cancel_response_generation()
            self.set_tts_cancel_requested(session_id, True)
            # Signal every worker to stop.
            session.stop_event.set()
            # Unblock audio_chunk_queue in WebSocket audio mode.
            session.audio_chunk_queue.put(None)
            # Wait for workers to exit.
            for worker in session.workers:
                logger.info(
                    "[ENGINE] waiting for join: session=%s worker=%s alive_before=%s",
                    session_id,
                    worker.name,
                    worker.is_alive(),
                )
                worker.join(timeout=3.0)
                logger.info(
                    "[ENGINE] join result: session=%s worker=%s alive_after=%s",
                    session_id,
                    worker.name,
                    worker.is_alive(),
                )

            self._save_audio_log(session)

            alive = [w for w in session.workers if w.is_alive()]
            if alive:
                logger.warning("[ENGINE] unstopped workers: %s", [w.name for w in alive])
            else:
                logger.info("[ENGINE] all workers have stopped: %s", session_id)

            logger.info(
                "[ENGINE] current active threads: %s",
                ", ".join(thread.name for thread in threading.enumerate()),
            )

            session.is_active = False
            logger.info("[ENGINE] session stopped: %s", session_id)
        return True

    def _save_audio_log(self, session: DialogueSession) -> None:
        if not self._settings.audio_logging:
            return
        logger.debug("[ENGINE] audio log stop requested: %s", session.session_id)

    def _save_audio_log_entry(self, session: DialogueSession, entry: AudioLogEntry) -> None:
        output_dir = Path.cwd() / "audio_logs" / session.session_id
        output_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = output_dir / "manifest.jsonl"

        timestamp = datetime.fromtimestamp(entry.timestamp_ns / 1_000_000_000)
        base_name = f"{entry.sequence:06d}_{timestamp:%Y%m%d_%H%M%S_%f}_{entry.source}"

        if entry.audio_format == "wav":
            output_path = output_dir / f"{base_name}.wav"
            try:
                if entry.audio_bytes.startswith(b"RIFF") and entry.audio_bytes[8:12] == b"WAVE":
                    output_path.write_bytes(entry.audio_bytes)
                else:
                    with closing(cast(wave.Wave_write, wave.open(str(output_path), "wb"))) as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(entry.sample_rate or session.audio_sample_rate)
                        wf.writeframes(entry.audio_bytes)
                self._append_manifest_entry(
                    manifest_path,
                    entry,
                    output_path.name,
                )
                logger.debug("[ENGINE] audio log saved: %s", output_path)
            except OSError as exc:
                logger.warning("[ENGINE] audio log save failed: %s", exc)
            return

        if entry.audio_format == "mp3":
            suffix = ""
            if entry.utterance_id is not None:
                suffix += f"_utt{entry.utterance_id:06d}"
            if entry.segment_index is not None and entry.segment_count is not None:
                suffix += f"_seg{entry.segment_index:02d}of{entry.segment_count:02d}"
            output_path = output_dir / f"{base_name}{suffix}.mp3"
            try:
                output_path.write_bytes(entry.audio_bytes)
                self._append_manifest_entry(
                    manifest_path,
                    entry,
                    output_path.name,
                )
                logger.debug("[ENGINE] audio log saved: %s", output_path)
            except OSError as exc:
                logger.warning("[ENGINE] audio log save failed: %s", exc)
            return

        logger.warning("[ENGINE] unknown audio format for log: %s", entry.audio_format)

    def _append_manifest_entry(self, manifest_path: Path, entry: AudioLogEntry, file_name: str) -> None:
        record = {
            "sequence": entry.sequence,
            # Backward compatibility: timestamp_ns is the start timestamp.
            "timestamp_ns": entry.timestamp_ns,
            "start_timestamp_ns": entry.start_timestamp_ns,
            "end_timestamp_ns": entry.end_timestamp_ns,
            "logged_at_ns": entry.logged_at_ns,
            "source": entry.source,
            "audio_format": entry.audio_format,
            "file_name": file_name,
            "transcript": entry.transcript,
            "utterance_id": entry.utterance_id,
            "segment_index": entry.segment_index,
            "segment_count": entry.segment_count,
        }
        try:
            with manifest_path.open("a", encoding="utf-8") as manifest_fp:
                manifest_fp.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("[ENGINE] manifest save failed: %s", exc)

    def record_user_audio_chunk(self, session_id: str, audio_bytes: bytes) -> bool:
        session = self.sessions.get(session_id)
        if not session:
            return False

        with session.audio_lock:
            session.audio_user_buffer.append(
                AudioChunk(
                    timestamp_ns=time.time_ns(),
                    audio_bytes=audio_bytes,
                )
            )
        return True

    def flush_user_audio_log(self, session_id: str, transcript: str) -> bool:
        session = self.sessions.get(session_id)
        if not session:
            return False

        normalized_text = transcript.strip()
        if not normalized_text:
            with session.audio_lock:
                session.audio_user_buffer.clear()
            return False

        with session.audio_lock:
            audio_chunks = list(session.audio_user_buffer)
            session.audio_user_buffer.clear()

        if not audio_chunks:
            return False

        audio_bytes = b"".join(chunk.audio_bytes for chunk in audio_chunks)
        start_timestamp_ns = audio_chunks[0].timestamp_ns
        return self._record_audio_log(
            session_id,
            source="user",
            audio_format="wav",
            audio_bytes=audio_bytes,
            transcript=normalized_text,
            sample_rate=self._settings.sample_rate,
            start_timestamp_ns=start_timestamp_ns,
        )

    def record_system_audio_chunk(
        self,
        session_id: str,
        audio_bytes: bytes,
        utterance_id: int,
        segment_index: int,
        segment_count: int,
        audio_format: str = "wav",
        sample_rate: int | None = None,
    ) -> bool:
        return self._record_audio_log(
            session_id,
            source="system",
            audio_format=audio_format,
            audio_bytes=audio_bytes,
            utterance_id=utterance_id,
            segment_index=segment_index,
            segment_count=segment_count,
            sample_rate=sample_rate,
        )

    def _record_audio_log(
        self,
        session_id: str,
        source: str,
        audio_format: str,
        audio_bytes: bytes,
        transcript: str | None = None,
        utterance_id: int | None = None,
        segment_index: int | None = None,
        segment_count: int | None = None,
        sample_rate: int | None = None,
        start_timestamp_ns: int | None = None,
        end_timestamp_ns: int | None = None,
    ) -> bool:
        session = self.sessions.get(session_id)
        if not session:
            return False

        logged_at_ns = time.time_ns()
        duration_ns = self._estimate_audio_duration_ns(audio_format, audio_bytes, sample_rate)
        effective_start_timestamp_ns = start_timestamp_ns if start_timestamp_ns is not None else logged_at_ns
        if end_timestamp_ns is not None:
            effective_end_timestamp_ns = end_timestamp_ns
        elif duration_ns is not None:
            effective_end_timestamp_ns = effective_start_timestamp_ns + duration_ns
        else:
            effective_end_timestamp_ns = effective_start_timestamp_ns

        with session.audio_lock:
            session.audio_log_sequence += 1
            session.audio_log_queue.put(
                AudioLogEntry(
                    sequence=session.audio_log_sequence,
                    timestamp_ns=effective_start_timestamp_ns,
                    start_timestamp_ns=effective_start_timestamp_ns,
                    end_timestamp_ns=effective_end_timestamp_ns,
                    logged_at_ns=logged_at_ns,
                    source=source,
                    audio_format=audio_format,
                    audio_bytes=audio_bytes,
                    transcript=transcript,
                    sample_rate=sample_rate,
                    utterance_id=utterance_id,
                    segment_index=segment_index,
                    segment_count=segment_count,
                )
            )
        return True

    def _estimate_audio_duration_ns(
        self,
        audio_format: str,
        audio_bytes: bytes,
        sample_rate: int | None,
    ) -> int | None:
        normalized_format = audio_format.strip().lower()

        if normalized_format == "wav":
            if audio_bytes.startswith(b"RIFF") and audio_bytes[8:12] == b"WAVE":
                try:
                    with closing(cast(wave.Wave_read, wave.open(io.BytesIO(audio_bytes), "rb"))) as wf:
                        frame_rate = wf.getframerate()
                        frame_count = wf.getnframes()
                        if frame_rate > 0:
                            return int(round(frame_count * 1_000_000_000 / frame_rate))
                except (wave.Error, EOFError):
                    pass

            if sample_rate is None or sample_rate <= 0:
                return None
            # User-side chunks are PCM16 mono at the configured sample rate.
            return int(round(len(audio_bytes) * 1_000_000_000 / (2 * sample_rate)))

        return None

    def delete_session(self, session_id: str) -> bool:
        """Delete a session."""
        with self._lock:
            if session_id not in self.sessions:
                return False
            session = self.sessions[session_id]
            if session.is_active:
                self.stop_session(session_id)
            del self.sessions[session_id]
            logger.info("[ENGINE] セッション削除: %s", session_id)
        return True

    def send_command(self, session_id: str, command: str) -> bool:
        """Send a command to a session."""
        session = self.sessions.get(session_id)
        if not session:
            logger.error("[ENGINE] セッション見つかりません: %s", session_id)
            return False
        session.command_queue.put(command)
        return True

    def send_stt_event(self, session_id: str, event: dict) -> bool:
        """Send an STT event for the streaming audio API."""
        session = self.sessions.get(session_id)
        if not session:
            return False
        session.stt_event_queue.put(event)
        return True

    def get_session(self, session_id: str) -> Optional[DialogueSession]:
        """Get a session."""
        return self.sessions.get(session_id)

    def begin_tts_utterance(self, session_id: str, text: str, streaming: bool = False) -> int | None:
        """Start playback tracking for a system utterance."""
        session = self.sessions.get(session_id)
        if not session:
            return None

        with session.tts_state_lock:
            session.current_tts_utterance_id += 1
            session.current_tts_text = text
            session.current_tts_total_segments = 0 if streaming else len(self._split_tts_segments(text))
            session.current_tts_generation_complete = not streaming
            session.current_tts_streaming = streaming
            session.current_tts_sent_texts.clear()
            session.current_tts_completion_notified = False
            session.current_tts_played_segments.clear()
            session.tts_cancel_requested = False
            session.system_speaking = True
            session.tts_state_lock.notify_all()
            return session.current_tts_utterance_id

    def spoken_string_for_position(self, session_id: str, position: dict, language_code: str) -> str | None:
        session = self.sessions.get(session_id)
        if session is None:
            return None
        with session.tts_state_lock:
            utterance_id = position.get("utterance_id")
            if (isinstance(utterance_id, bool) or not isinstance(utterance_id, int)
                    or utterance_id <= 0 or utterance_id != session.current_tts_utterance_id):
                return None
            if session.current_tts_streaming:
                return get_stream_spoken_string(session.current_tts_sent_texts, language_code,
                                                position.get("completed_units"))
            if position.get("segment_count") != session.current_tts_total_segments:
                return None
            return get_spoken_string(session.current_tts_text, language_code,
                                     position.get("completed_units"), session.current_tts_total_segments)

    def complete_tts_generation(self, session_id: str, utterance_id: int, count: int) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            return
        with session.tts_state_lock:
            if utterance_id != session.current_tts_utterance_id or session.tts_cancel_requested:
                return
            session.current_tts_total_segments = count
            session.current_tts_generation_complete = True
            self._notify_tts_completion(session)
            session.tts_state_lock.notify_all()

    @staticmethod
    def _notify_tts_completion(session):
        complete = (session.current_tts_generation_complete
                    and all(i in session.current_tts_played_segments
                            for i in range(1, session.current_tts_total_segments + 1)))
        if complete and not session.current_tts_completion_notified and not session.tts_cancel_requested:
            session.current_tts_completion_notified = True
            session.system_speaking = False
            session.tts_playback_event_queue.put(TtsPlaybackEvent(
                session_id=session.session_id, utterance_id=session.current_tts_utterance_id, completed=True))

    def set_tts_cancel_requested(self, session_id: str, requested: bool) -> bool:
        """Update the TTS send suppression flag."""
        session = self.sessions.get(session_id)
        if not session:
            return False
        with session.tts_state_lock:
            was_requested = session.tts_cancel_requested
            utterance_id = session.current_tts_utterance_id
            session.tts_cancel_requested = requested
            if requested:
                session.system_speaking = False
            session.tts_state_lock.notify_all()
        if requested and not was_requested and self.tts_stop_callback is not None:
            self.tts_stop_callback(session_id, "cancel", utterance_id)
        return True

    def get_current_tts_utterance_id(self, session_id: str) -> int:
        """Return the current utterance id for the session, or 0 if none exists."""
        session = self.sessions.get(session_id)
        if not session:
            return 0
        with session.tts_state_lock:
            return session.current_tts_utterance_id

    def is_tts_cancel_requested(self, session_id: str) -> bool:
        """Return the current TTS send suppression state."""
        session = self.sessions.get(session_id)
        return bool(session and session.tts_cancel_requested)

    def clear_tts_cancel_requested(self, session_id: str) -> bool:
        """Clear the TTS send suppression flag."""
        return self.set_tts_cancel_requested(session_id, False)

    def record_tts_segment_playback_done(
        self,
        session_id: str,
        utterance_id: int,
        segment_index: int,
        segment_count: int,
    ) -> tuple[int, int, bool] | None:
        """Record completion of a playback segment."""
        session = self.sessions.get(session_id)
        if not session:
            return None

        with session.tts_state_lock:
            if utterance_id != session.current_tts_utterance_id:
                return None

            if segment_index <= 0 or session.tts_cancel_requested:
                return None
            if session.current_tts_generation_complete and segment_index > session.current_tts_total_segments:
                return None
            session.current_tts_played_segments.add(segment_index)
            self._notify_tts_completion(session)
            session.tts_state_lock.notify_all()
            return (len(session.current_tts_played_segments), session.current_tts_total_segments,
                    session.system_speaking)

    def wait_for_tts_segment_playback_done(
        self,
        session_id: str,
        utterance_id: int,
        segment_index: int,
        timeout: float = 30.0,
    ) -> bool:
        """Wait for a segment playback completion or cancel."""
        session = self.sessions.get(session_id)
        if not session:
            return False

        deadline = time.monotonic() + timeout
        with session.tts_state_lock:
            while True:
                if utterance_id != session.current_tts_utterance_id:
                    return False
                if session.tts_cancel_requested:
                    return False
                if segment_index in session.current_tts_played_segments:
                    return True

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "[ENGINE] playback ack timeout: session=%s utterance=%s segment=%d",
                        session_id,
                        utterance_id,
                        segment_index,
                    )
                    return False

                session.tts_state_lock.wait(timeout=remaining)

    def list_sessions(self) -> list:
        """Return the list of active sessions."""
        with self._lock:
            return [s.session_id for s in self.sessions.values() if s.is_active]
