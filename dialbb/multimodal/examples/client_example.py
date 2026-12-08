import asyncio
import base64
import io
import json
import signal
import sys
import argparse
import threading
import urllib.error
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field

import sounddevice as sd
import websockets


RATE = 16000
CHANNELS = 1
DTYPE = "int16"
CHUNK = 1600

AUX_DATA_DEBUG = {
    "debug": True,
    "source": "client_example.py",
}

running = True


@dataclass
class PlaybackState:
    generation: int = 0
    stop_reason: str = "cancel"
    stopped_utterance_id: int = 0
    current_utterance_id: int = 0
    segment_count: int = 0
    streaming: bool = False
    completed_segments: int = 0
    active_segment_index: int = 0
    active_segment_pcm_bytes: int = 0
    active_segment_bytes_played: int = 0
    pending_playback_position: dict[str, int | float] | None = None
    progress_lock: threading.Lock = field(default_factory=threading.Lock)


def reset_tts_progress_state(playback_state: PlaybackState, utterance_id: int = 0, streaming: bool = False) -> None:
    with playback_state.progress_lock:
        playback_state.current_utterance_id = utterance_id
        playback_state.streaming = streaming
        playback_state.segment_count = 0
        playback_state.completed_segments = 0
        playback_state.active_segment_index = 0
        playback_state.active_segment_pcm_bytes = 0
        playback_state.active_segment_bytes_played = 0
        playback_state.pending_playback_position = None


def ensure_tts_progress_utterance(playback_state: PlaybackState, utterance_id: int) -> None:
    if not utterance_id:
        return

    with playback_state.progress_lock:
        if playback_state.current_utterance_id != utterance_id:
            playback_state.current_utterance_id = utterance_id
            playback_state.segment_count = 0
            playback_state.completed_segments = 0
            playback_state.active_segment_index = 0
            playback_state.active_segment_pcm_bytes = 0
            playback_state.active_segment_bytes_played = 0
            playback_state.pending_playback_position = None


def register_tts_segment_start(
    playback_state: PlaybackState,
    utterance_id: int,
    segment_index: int,
    segment_count: int,
    pcm_bytes_length: int,
) -> None:
    ensure_tts_progress_utterance(playback_state, utterance_id)
    with playback_state.progress_lock:
        playback_state.segment_count = max(playback_state.segment_count, segment_count)
        playback_state.active_segment_index = segment_index
        playback_state.active_segment_pcm_bytes = pcm_bytes_length
        playback_state.active_segment_bytes_played = 0


def mark_tts_segment_progress(playback_state: PlaybackState, played_pcm_bytes: int) -> None:
    with playback_state.progress_lock:
        if playback_state.active_segment_pcm_bytes <= 0:
            return
        playback_state.active_segment_bytes_played = min(
            playback_state.active_segment_pcm_bytes,
            max(playback_state.active_segment_bytes_played, played_pcm_bytes),
        )


def mark_tts_segment_completed(
    playback_state: PlaybackState,
    utterance_id: int,
    segment_index: int,
    segment_count: int,
) -> None:
    ensure_tts_progress_utterance(playback_state, utterance_id)
    with playback_state.progress_lock:
        playback_state.segment_count = max(playback_state.segment_count, segment_count)
        playback_state.completed_segments = max(playback_state.completed_segments, segment_index)
        playback_state.active_segment_index = 0
        playback_state.active_segment_pcm_bytes = 0
        playback_state.active_segment_bytes_played = 0


def consume_pending_playback_position(playback_state: PlaybackState) -> dict[str, int | float]:
    with playback_state.progress_lock:
        pending_aux_data = dict(playback_state.pending_playback_position or {})
        playback_state.pending_playback_position = None
        return pending_aux_data


def remember_interrupted_system_utterance_position(
    playback_state: PlaybackState,
    reason: str,
) -> None:
    if reason != "cancel":
        return

    with playback_state.progress_lock:
        if playback_state.pending_playback_position is not None:
            return
        if not playback_state.current_utterance_id or (not playback_state.streaming and playback_state.segment_count <= 0):
            return

        completed_units = playback_state.completed_segments
        if playback_state.active_segment_index > 0 and playback_state.active_segment_pcm_bytes > 0:
            active_progress = min(
                1.0,
                playback_state.active_segment_bytes_played / playback_state.active_segment_pcm_bytes,
            )
            completed_units = max(
                completed_units,
                (playback_state.active_segment_index - 1) + active_progress,
            )

        playback_state.pending_playback_position = {
            "utterance_id": playback_state.current_utterance_id,
            "completed_units": (max(0.0, completed_units) if playback_state.streaming
                                else min(playback_state.segment_count, max(0.0, completed_units))),
            "segment_count": playback_state.segment_count,
        }


def request_playback_stop(playback_state: PlaybackState, reason: str, utterance_id: int = 0) -> None:
    remember_interrupted_system_utterance_position(playback_state, reason or "cancel")
    playback_state.generation += 1
    playback_state.stop_reason = reason or "cancel"
    playback_state.stopped_utterance_id = max(playback_state.stopped_utterance_id, utterance_id)


def signal_handler(sig, frame):
    global running
    running = False
    print("\nStopping...", flush=True)


signal.signal(signal.SIGINT, signal_handler)


def log_client(message: str) -> None:
    print(f"[CLIENT] {message}", flush=True)


def to_http_base_url(server_url: str) -> str:
    parsed = urllib.parse.urlparse(server_url)
    scheme = parsed.scheme.lower()
    if scheme == "ws":
        target_scheme = "http"
    elif scheme == "wss":
        target_scheme = "https"
    elif scheme in {"http", "https"}:
        target_scheme = scheme
    else:
        raise ValueError(f"Unsupported server URL scheme: {server_url}")

    netloc = parsed.netloc or parsed.path
    if not netloc:
        raise ValueError(f"Invalid server URL: {server_url}")
    return f"{target_scheme}://{netloc}"


def to_ws_base_url(server_url: str) -> str:
    parsed = urllib.parse.urlparse(server_url)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        target_scheme = "ws"
    elif scheme == "https":
        target_scheme = "wss"
    elif scheme in {"ws", "wss"}:
        target_scheme = scheme
    else:
        raise ValueError(f"Unsupported server URL scheme: {server_url}")

    netloc = parsed.netloc or parsed.path
    if not netloc:
        raise ValueError(f"Invalid server URL: {server_url}")
    return f"{target_scheme}://{netloc}"


def looks_like_server_url(value: str) -> bool:
    return "://" in value


def create_session_id(server_url: str) -> str:
    http_base_url = to_http_base_url(server_url)
    request = urllib.request.Request(
        f"{http_base_url}/sessions",
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            payload = json.load(response)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to create session via {http_base_url}/sessions: {exc}") from exc

    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        raise RuntimeError("Server response did not include session_id")
    return session_id


# sends a message over the WebSocket connection in a thread-safe manner. It uses an asyncio lock to ensure that only one send operation occurs at a time, preventing
async def safe_send(websocket, send_lock, message: dict) -> None:
    async with send_lock:
        await websocket.send(json.dumps(message))


async def run_audio_io(operation, data):
    # Let the current read or write finish before its stream can be closed.
    task = asyncio.create_task(asyncio.to_thread(operation, data))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def print_aux_data(message: dict) -> None:
    aux_data = message.get("aux_data")
    if aux_data is None:
        payload = message.get("payload")
        if isinstance(payload, dict):
            aux_data = payload.get("aux_data")

    if aux_data is not None:
        print(f"aux_data: {json.dumps(aux_data, ensure_ascii=False)}", flush=True)


# continuously reads audio data from the microphone, encodes it in base64, and sends it to the server over the WebSocket connection. It uses a lock to ensure that only one send operation occurs at a time, preventing potential race conditions.
async def send_microphone(websocket, send_lock, mic, playback_state):
    global running

    while running:
        pcm, _overflowed = await run_audio_io(mic.read, CHUNK)
        if not running:
            break
        aux_data = dict(AUX_DATA_DEBUG)
        playback_position = consume_pending_playback_position(playback_state)

        message = {
            "action": "send_audio_chunk",
            "audio_data": base64.b64encode(pcm).decode("utf-8"),
            "aux_data": aux_data,
        }
        if playback_position:
            message["playback_position"] = playback_position
        await safe_send(websocket, send_lock, message)

# notifies the server that a TTS segment has finished playing. It sends a message with the utterance ID, segment index, and segment count to inform the server that the playback of the specified segment is complete.
async def send_tts_segment_playback_done(
    websocket,
    send_lock,
    utterance_id,
    segment_index,
    segment_count,
):
    # Notify the server that a TTS segment has finished playing
    await safe_send(
        websocket,
        send_lock,
        {
            "action": "tts_segment_playback_done",
            "utterance_id": utterance_id,
            "segment_index": segment_index,
            "segment_count": segment_count,
            "aux_data": AUX_DATA_DEBUG,
        },
    )
    log_client(
        f"playback_done sent: utterance={utterance_id} segment={segment_index}/{segment_count}"
    )


async def send_stop_audio_done(websocket, send_lock, reason: str) -> None:
    await safe_send(
        websocket,
        send_lock,
        {
            "action": "stop_audio_done",
            "reason": reason,
            "aux_data": AUX_DATA_DEBUG,
        },
    )
    log_client(f"stop_audio_done sent: reason={reason}")


async def handle_stop_audio_control(websocket, send_lock, playback_queue, playback_state) -> None:
    preserved_items = []
    dropped_items = 0
    while True:
        try:
            queued_item = playback_queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if queued_item is None:
            preserved_items.append(None)
            break
        if queued_item.get("_control") == "stop_audio":
            continue
        if int(queued_item.get("utterance_id") or 0) <= playback_state.stopped_utterance_id:
            dropped_items += 1
            continue
        preserved_items.append(queued_item)

    for queued_item in preserved_items:
        await playback_queue.put(queued_item)

    log_client(
        "stop_audio handled: "
        f"reason={playback_state.stop_reason} stopped_utterance={playback_state.stopped_utterance_id} "
        f"preserved={len(preserved_items)} dropped={dropped_items}"
    )

    await send_stop_audio_done(websocket, send_lock, playback_state.stop_reason)


# decodes a WAV audio payload from bytes and returns the raw PCM audio data. It uses the wave module to read the WAV file format and extract the audio frames.
def decode_wav_payload(wav_bytes: bytes) -> bytes:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
        # Read the WAV file and return the raw PCM audio data
        return wav_file.readframes(wav_file.getnframes())


async def play_pcm_interruptible(
    output_stream,
    pcm_bytes: bytes,
    playback_state: PlaybackState,
    generation: int,
) -> bool:
    bytes_per_chunk = CHUNK * CHANNELS * output_stream.samplesize
    for offset in range(0, len(pcm_bytes), bytes_per_chunk):
        if generation != playback_state.generation:
            return True
        await run_audio_io(output_stream.write, pcm_bytes[offset:offset + bytes_per_chunk])
        if generation != playback_state.generation:
            return True
        mark_tts_segment_progress(
            playback_state,
            min(len(pcm_bytes), offset + bytes_per_chunk),
        )
    return generation != playback_state.generation


# handles the playback of audio segments received from the server. It reads audio data from a queue, decodes it, and plays it through the audio output stream. It also notifies the server when each segment has finished playing.
async def playback_worker(websocket, send_lock, playback_queue, playback_state, output_device=None):
    global running

    # Open an audio output stream for playback
    output_stream = sd.RawOutputStream(
        device=output_device,
        dtype=DTYPE,
        channels=CHANNELS,
        samplerate=RATE,
        blocksize=CHUNK,
        latency="low",
    )

    try:
        output_stream.start()
        while running:
            try:
                # Get the next payload from the playback queue, waiting if necessary
                payload = await playback_queue.get()
            except asyncio.CancelledError:
                break

            if payload is None:
                break

            if payload.get("_control") == "stop_audio":
                log_client(
                    f"stop_audio received in playback loop: reason={payload.get('reason')} "
                    f"utterance={int(payload.get('utterance_id') or 0)}"
                )
                output_stream.abort()
                output_stream.start()
                await handle_stop_audio_control(websocket, send_lock, playback_queue, playback_state)
                continue

            # Extract segment information from the payload
            generation = playback_state.generation
            utterance_id = int(payload.get("utterance_id") or 0)
            segment_index = int(payload["segment_index"])
            segment_count = int(payload["segment_count"])

            if utterance_id <= playback_state.stopped_utterance_id:
                log_client(
                    f"audio skipped as stopped: utterance={utterance_id} segment={segment_index}/{segment_count} "
                    f"stopped_utterance={playback_state.stopped_utterance_id}"
                )
                continue

            if int(payload.get("_generation", generation)) != generation:
                log_client(
                    f"audio skipped as stale generation: utterance={utterance_id} "
                    f"segment={segment_index}/{segment_count} payload_generation={payload.get('_generation')} "
                    f"current_generation={generation}"
                )
                continue

            # Decode the base64-encoded WAV audio data and convert it to PCM bytes
            wav_bytes = base64.b64decode(payload["audio"])
            pcm_bytes = decode_wav_payload(wav_bytes)
            register_tts_segment_start(
                playback_state,
                utterance_id,
                segment_index,
                segment_count,
                len(pcm_bytes),
            )
            log_client(
                f"playback start: utterance={utterance_id} segment={segment_index}/{segment_count} "
                f"wav_bytes={len(wav_bytes)} pcm_bytes={len(pcm_bytes)} generation={generation}"
            )

            interrupted = await play_pcm_interruptible(
                output_stream,
                pcm_bytes,
                playback_state,
                generation,
            )

            if generation != playback_state.generation or interrupted:
                log_client(
                    f"playback interrupted: utterance={utterance_id} segment={segment_index}/{segment_count} "
                    f"start_generation={generation} current_generation={playback_state.generation}"
                )
                continue

            log_client(
                f"playback finished: utterance={utterance_id} segment={segment_index}/{segment_count}"
            )
            mark_tts_segment_completed(
                playback_state,
                utterance_id,
                segment_index,
                segment_count,
            )

            # Notify the server that the TTS segment playback is done
            await send_tts_segment_playback_done(
                websocket,
                send_lock,
                utterance_id,
                segment_index,
                segment_count,
            )
    finally:
        output_stream.close()


# handles incoming messages from the server over the WebSocket connection. It processes different types of events, such as audio data, session join notifications, and error messages. Audio data is added to a playback queue for processing by the playback worker.
async def receiver(websocket, playback_queue, playback_state):
    global running

    while running:
        # Wait for a message from the server
        message = json.loads(await websocket.recv())
        event = message["event"]

        if event == "system_message":
            payload = message.get("payload", {})
            utterance_id = int(payload.get("utterance_id") or 0)
            reset_tts_progress_state(playback_state, utterance_id, bool(payload.get("streaming")))
            log_client(f"event system_message: utterance={utterance_id}")
            continue

        if event == "system_message_completed":
            payload = message.get("payload", {})
            with playback_state.progress_lock:
                if playback_state.current_utterance_id == int(payload.get("utterance_id") or 0):
                    playback_state.segment_count = int(payload.get("segment_count") or 0)
            continue

        if event == "audio_data":
            # Add the received audio data payload to the playback queue for processing by the playback worker
            print_aux_data(message)
            payload = dict(message["payload"])
            log_client(
                f"event audio_data: utterance={int(payload.get('utterance_id') or 0)} "
                f"segment={int(payload.get('segment_index') or 0)}/{int(payload.get('segment_count') or 0)} "
                f"wav_bytes={len(base64.b64decode(payload['audio']))} current_generation={playback_state.generation}"
            )
            if int(payload.get("utterance_id") or 0) <= playback_state.stopped_utterance_id:
                log_client(
                    f"audio_data dropped before queue: utterance={int(payload.get('utterance_id') or 0)} "
                    f"stopped_utterance={playback_state.stopped_utterance_id}"
                )
                continue
            payload["_generation"] = playback_state.generation
            await playback_queue.put(payload)
            log_client(
                f"audio queued: utterance={int(payload.get('utterance_id') or 0)} "
                f"segment={int(payload.get('segment_index') or 0)}/{int(payload.get('segment_count') or 0)} "
                f"queue_size={playback_queue.qsize()} generation={payload['_generation']}"
            )
        elif event == "stop_audio":
            print_aux_data(message)
            log_client(
                f"event stop_audio: reason={message.get('payload', {}).get('reason')} "
                f"utterance={int(message.get('payload', {}).get('utterance_id') or 0)}"
            )
            request_playback_stop(
                playback_state,
                str(message.get("payload", {}).get("reason") or "cancel"),
                int(message.get("payload", {}).get("utterance_id") or 0),
            )
            await playback_queue.put(
                {
                    "_control": "stop_audio",
                    "reason": playback_state.stop_reason,
                    "utterance_id": playback_state.stopped_utterance_id,
                }
            )
        elif event == "joined_session":
            print_aux_data(message)
            print("joined:", message["payload"]["session_id"], flush=True)
            log_client(f"joined session: {message['payload']['session_id']}")
        elif event == "error":
            print_aux_data(message)
            print("error:", message["payload"]["message"], flush=True)
            log_client(f"event error: {message['payload']['message']}")
        else:
            print_aux_data(message)
            log_client(f"event {event}: {json.dumps(message.get('payload', {}), ensure_ascii=False)}")


# runs the WebSocket client, connecting to the server and managing the microphone input, audio playback, and message handling. It sets up tasks for sending microphone data, receiving messages, and playing back audio segments.
async def run_client(
    session_id: str,
    server_url: str = "ws://localhost:5000",
    *,
    input_device: int | None = None,
    output_device: int | None = None,
) -> None:
    ws_base_url = to_ws_base_url(server_url)
    ws_url = f"{ws_base_url}/dialogue/ws/{session_id}"
    print(f"Connecting to {ws_url}...", flush=True)

    # Open a microphone input stream with the specified format, channels, rate, and chunk size
    mic = sd.RawInputStream(
        device=input_device,
        dtype=DTYPE,
        channels=CHANNELS,
        samplerate=RATE,
        blocksize=CHUNK,
        latency="low",
    )

    playback_queue = asyncio.Queue()
    playback_state = PlaybackState()
    send_lock = asyncio.Lock()

    try:
        # Connect to the WebSocket server and handle the dialogue session
        async with websockets.connect(ws_url) as websocket:
            print("✓ Connected\n", flush=True)

            # Receive the welcome message from the server and print it
            welcome_msg = await websocket.recv()
            welcome = json.loads(welcome_msg)
            print(f"Server: {welcome}\n", flush=True)

            print("Starting dialogue...", flush=True)

            # Notify the server that the dialogue session is starting
            await safe_send(
                websocket,
                send_lock,
                {"action": "start_dialogue", "aux_data": AUX_DATA_DEBUG},
            )

            # Create tasks for sending microphone data, receiving messages, and playing back audio segments
            mic.start()
            tasks = (
                asyncio.create_task(send_microphone(websocket, send_lock, mic, playback_state)),
                asyncio.create_task(receiver(websocket, playback_queue, playback_state)),
                asyncio.create_task(
                    playback_worker(websocket, send_lock, playback_queue, playback_state, output_device)
                ),
            )

            try:
                while running:
                    done, _ = await asyncio.wait(
                        tasks, timeout=0.1, return_when=asyncio.FIRST_COMPLETED
                    )
                    if done:
                        for task in done:
                            task.result()
                        break
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

                try:
                    # Notify the server that the dialogue session is ending
                    await safe_send(
                        websocket,
                        send_lock,
                        {"action": "end_dialogue", "aux_data": AUX_DATA_DEBUG},
                    )
                except Exception:
                    pass

    except sd.PortAudioError:
        raise
    except Exception as e:
        print(e)

    finally:
        mic.close()
        print("Exit")


async def main():
    parser = argparse.ArgumentParser(description="WebSocket client example")
    parser.add_argument("session_id", nargs="?", help="Session ID")
    parser.add_argument("server_url", nargs="?", default="ws://localhost:5000",
        help="WebSocket server URL (default: %(default)s)"
    )
    parser.add_argument("--list-devices", action="store_true", help="List audio devices and exit")
    parser.add_argument("--input-device", type=int, metavar="ID", help="Microphone device ID")
    parser.add_argument("--output-device", type=int, metavar="ID", help="Speaker device ID")
    args = parser.parse_args()

    devices = sd.query_devices()
    if args.list_devices:
        print(devices if devices else "No audio devices detected by PortAudio.")
        return

    if not devices:
        parser.exit(1, "No audio devices detected by PortAudio. Check your OS audio setup.\n")

    for direction, device, check_settings in (
        ("input", args.input_device, sd.check_input_settings),
        ("output", args.output_device, sd.check_output_settings),
    ):
        try:
            check_settings(device=device, channels=CHANNELS, dtype=DTYPE, samplerate=RATE)
        except sd.PortAudioError as exc:
            selected = "default" if device is None else str(device)
            parser.exit(
                1,
                f"Cannot use {direction} device ({selected}) at {RATE} Hz, mono {DTYPE}: {exc}. "
                f"Use --list-devices and --{direction}-device ID to select a device.\n",
            )

    session_id = args.session_id
    server_url = args.server_url

    if session_id and looks_like_server_url(session_id) and server_url == parser.get_default("server_url"):
        server_url = session_id
        session_id = None

    if not session_id:
        session_id = await asyncio.to_thread(create_session_id, server_url)
        print(f"Created session: {session_id}", flush=True)
        log_client(f"session created automatically: {session_id}")

    try:
        await run_client(
            session_id,
            server_url,
            input_device=args.input_device,
            output_device=args.output_device,
        )
    except sd.PortAudioError as exc:
        parser.exit(1, f"Audio stream error: {exc}. Check your audio devices with --list-devices.\n")


if __name__ == "__main__":
    asyncio.run(main())
