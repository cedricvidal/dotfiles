#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10,<3.13"
# dependencies = [
#     "rich-click",
#     "faster-whisper",
#     # faster-whisper 1.2.1 calls av.open(metadata_errors=...), which PyAV 19 removed.
#     "av<19",
#     "modal>=1.7,<2",
#     "opentelemetry-sdk>=1.30,<2",
#     "httpx>=0.28,<1",
# ]
# ///
"""
Transcribe a multi-track recording (one speaker per audio track) into a single
speaker-labeled transcript.

Each audio track is chunked locally at speech pauses and transcribed on its own.
Every segment is tagged with its track's speaker and restored to the original
recording timeline before merging. No
diarization model is involved: the speaker labels are exact as long as each
voice sits on its own track (for example an OBS recording with the microphone
on track 1 and the desktop audio on track 2).

Requires ffmpeg and ffprobe on the PATH.
"""

import json
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import rich_click as click
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import StatusCode, get_current_span, set_span_in_context

# Configure rich-click
click.rich_click.USE_RICH_MARKUP = True
click.rich_click.USE_MARKDOWN = True

MODAL_APP_NAME = "audio-transcribe-tracks"
# Must provide the CUDA 12 + cuDNN 9 libraries that faster-whisper (ctranslate2) needs.
MODAL_BASE_IMAGE = "nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04"
MODAL_CACHE_VOLUME = "whisper-model-cache"
MODAL_CACHE_DIR = "/cache"
SAMPLE_RATE = 16000
MAX_CHUNK_SECONDS = 300


@dataclass
class AudioChunk:
    track: int
    start: float
    end: float
    speech_seconds: float | None
    audio: bytes


def plan_chunks(speech, total_samples, target_seconds=120):
    """Group unpadded Silero intervals; preserve silence within each slice."""
    groups = []
    target = round(target_seconds * SAMPLE_RATE)
    maximum = MAX_CHUNK_SECONDS * SAMPLE_RATE
    for interval in speech:
        start, end = interval["start"], interval["end"]
        # Silero normally enforces this cap; splitting here also bounds callers'
        # intervals when there is no usable silence in a very long utterance.
        while start < end:
            stop = min(end, start + maximum)
            if groups and (
                groups[-1][2] >= target or stop - groups[-1][0] > maximum
            ):
                groups.append([start, stop, stop - start])
            elif groups:
                groups[-1][1] = stop
                groups[-1][2] += stop - start
            else:
                groups.append([start, stop, stop - start])
            start = stop

    padding = round(0.4 * SAMPLE_RATE)
    result = []
    for i, (start, end, samples) in enumerate(groups):
        left = (groups[i - 1][1] + start) // 2 if i else 0
        right = (end + groups[i + 1][0]) // 2 if i + 1 < len(groups) else total_samples
        result.append((max(left, start - padding), min(right, end + padding), samples))
    return result


def prepare_chunks(path, track, directory, telemetry, target_seconds=120, chunking=True):
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    with telemetry.span("decode", track=track + 1) as span:
        audio = decode_audio(str(path), sampling_rate=SAMPLE_RATE)
        span.set_attribute("audio_seconds", len(audio) / SAMPLE_RATE)
    if chunking and len(audio):
        with telemetry.span("vad", track=track + 1) as span:
            speech = get_speech_timestamps(
                audio,
                vad_options=VadOptions(
                    min_silence_duration_ms=500,
                    speech_pad_ms=0,
                    max_speech_duration_s=MAX_CHUNK_SECONDS,
                ),
            )
            span.set_attribute(
                "speech_seconds",
                sum(interval["end"] - interval["start"] for interval in speech) / SAMPLE_RATE,
            )
    else:
        speech = []
    with telemetry.span("chunk_plan", track=track + 1) as span:
        if chunking:
            ranges = plan_chunks(speech, len(audio), target_seconds)
        else:
            ranges = [(0, len(audio), len(audio))] if len(audio) else []
        span.set_attribute("audio_seconds", len(audio) / SAMPLE_RATE)
        if chunking:
            span.set_attribute("speech_seconds", sum(item[2] for item in ranges) / SAMPLE_RATE)
        span.set_attribute("chunk_count", len(ranges))
    del audio
    chunks = []
    for index, (start, end, speech_samples) in enumerate(ranges):
        with telemetry.span("chunk_encode", track=track + 1) as span:
            span.set_attribute("chunk", index + 1)
            span.set_attribute("audio_start_seconds", start / SAMPLE_RATE)
            span.set_attribute("audio_seconds", (end - start) / SAMPLE_RATE)
            if chunking:
                span.set_attribute("speech_seconds", speech_samples / SAMPLE_RATE)
            dest = directory / f"chunk-{track}-{index}.flac"
            try:
                subprocess.run(
                    ["ffmpeg", "-v", "error", "-y", "-ss", f"{start / SAMPLE_RATE:.6f}",
                     "-i", str(path), "-t", f"{(end - start) / SAMPLE_RATE:.6f}",
                     "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "flac", str(dest)],
                    check=True,
                )
                payload = dest.read_bytes()
            finally:
                dest.unlink(missing_ok=True)
            span.set_attribute("payload_bytes", len(payload))
            chunks.append(AudioChunk(
                track, start / SAMPLE_RATE, end / SAMPLE_RATE,
                speech_samples / SAMPLE_RATE if chunking else None, payload,
            ))
    return chunks


def restore_chunk_timestamps(chunks, results, track_count):
    if len(chunks) != len(results):
        raise ValueError("Transcription returned an unexpected number of chunk results")
    per_track = [[] for _ in range(track_count)]
    for chunk, segments in zip(chunks, results):
        for start, end, text in segments:
            start = max(chunk.start, chunk.start + start)
            end = min(chunk.end, chunk.start + end)
            if end > start:
                per_track[chunk.track].append((start, end, text))
    for segments in per_track:
        segments.sort(key=lambda segment: (segment[0], segment[1]))
    return per_track


class Telemetry:
    """Local OpenTelemetry spans with no global provider or network exporter."""

    def __init__(self):
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider(
            resource=Resource({"service.name": "audio-transcribe-tracks"}),
            sampler=ALWAYS_ON,
            shutdown_on_exit=False,
        )
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = self.provider.get_tracer("audio-transcribe-tracks")
        self.root = self.tracer.start_span("transcription")
        if not self.root.is_recording():
            self.provider.shutdown()
            raise click.ClickException("Client tracing requires OTEL_SDK_DISABLED to be unset or false.")

    @contextmanager
    def span(self, stage, track=None, payload_bytes=0):
        attributes = {
            "payload_bytes": payload_bytes,
            "admission_retries": 0,
        }
        if track is not None:
            attributes["track"] = track
        current = get_current_span().get_span_context()
        context = (
            None if current.trace_id == self.root.get_span_context().trace_id
            else set_span_in_context(self.root)
        )
        with self.tracer.start_as_current_span(
            stage,
            context=context,
            attributes=attributes,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                yield span
            except BaseException:
                span.set_status(StatusCode.ERROR)
                self.root.set_status(StatusCode.ERROR)
                raise
            else:
                span.set_status(StatusCode.OK)

    def report(self, trace_output=None):
        if self.root.status.status_code != StatusCode.ERROR:
            self.root.set_status(StatusCode.OK)
        self.root.end()
        spans = self.exporter.get_finished_spans()
        root = next(
            span for span in spans
            if span.context.span_id == self.root.get_span_context().span_id
        )
        events = sorted(
            (span for span in spans if span is not root), key=lambda span: span.start_time
        )
        elapsed = (root.end_time - root.start_time) / 1e9
        lines = [
            f"Client OpenTelemetry (in memory): {elapsed:.2f}s total wall time",
            "Stage                  Track   Start(s)  Elapsed(s)  Payload(MiB)  Retries  Status",
        ]
        for span in events:
            attributes = span.attributes
            track = str(attributes.get("track", "-"))
            lines.append(
                f"{span.name:<22} {track:>5} {(span.start_time - root.start_time) / 1e9:>10.2f}"
                f" {(span.end_time - span.start_time) / 1e9:>11.2f}"
                f" {attributes['payload_bytes'] / 1024**2:>13.2f}"
                f" {attributes['admission_retries']:>8}  {span.status.status_code.name.lower()}"
            )
        edges = sorted(
            edge
            for span in events if span.name == "modal_request" and span.end_time > span.start_time
            for edge in ((span.start_time, 1), (span.end_time, -1))
        )
        active = peak = 0
        for _timestamp, change in edges:
            active += change
            peak = max(peak, active)
        if edges:
            lines.append(f"Peak in-flight chunk requests: {peak} (not measured GPU concurrency)")
        lines.append("Timings may overlap. Request times include transfer, admission waits and processing.")
        try:
            click.echo("\n".join(lines), err=True)
            if trace_output is not None:
                body = "[\n" + ",\n".join(span.to_json() for span in spans) + "\n]\n"
                Path(trace_output).write_text(body, encoding="utf-8")
                click.echo("Complete OpenTelemetry spans saved to the requested local trace file.", err=True)
        finally:
            self.provider.shutdown()


def transcribe_audio(audio, model_name, language, device, compute_type, download_root,
                     model_cache=None, timings=None, subtitle_timing=False):
    """
    Transcribe one mono audio track given as encoded bytes.

    Returns a list of (start, end, text) tuples, in seconds.

    This function runs both locally and inside a serialized Modal Server.
    Keep imports inside the body and do not reference module globals.
    """
    import os
    import tempfile
    import time

    from faster_whisper import WhisperModel

    with tempfile.NamedTemporaryFile(suffix=".flac", delete=False) as f:
        f.write(audio)
        path = f.name
    try:
        models = model_cache if model_cache is not None else {}
        measurements = timings if timings is not None else {}
        key = (model_name, device, compute_type, download_root)
        measurements["model_cache_hit"] = key in models
        measurements["model_load_seconds"] = 0.0
        if key not in models:
            started = time.monotonic()
            models[key] = WhisperModel(
                model_name,
                device=device,
                compute_type=compute_type,
                download_root=download_root,
            )
            measurements["model_load_seconds"] = time.monotonic() - started
        model = models[key]
        started = time.monotonic()
        segments, _info = model.transcribe(
            path,
            language=language,
            # Each track is silent while the other speaker talks. VAD keeps
            # Whisper from inventing text in those silences.
            vad_filter=True,
            beam_size=5,
            condition_on_previous_text=False,
            word_timestamps=subtitle_timing,
        )
        measurements["transcribe_setup_seconds"] = time.monotonic() - started
        started = time.monotonic()
        result = []
        for segment in segments:
            if not segment.text.strip():
                continue
            if not subtitle_timing:
                result.append((segment.start, segment.end, segment.text.strip()))
                continue
            if not segment.words:
                raise RuntimeError("Subtitle transcription returned no word alignment")
            cue = []
            for word in segment.words:
                if cue and (
                    word.start - cue[-1].end > 0.8
                    or word.end - cue[0].start > 6
                    or len("".join(w.word for w in cue) + word.word) > 80
                ):
                    result.append((cue[0].start, cue[-1].end,
                                   "".join(w.word for w in cue).strip()))
                    cue = []
                cue.append(word)
            if cue:
                result.append((cue[0].start, cue[-1].end,
                               "".join(w.word for w in cue).strip()))
        measurements["segment_generation_seconds"] = time.monotonic() - started
        return result
    finally:
        os.remove(path)


def count_audio_tracks(path):
    """Number of audio streams in the file."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return len(json.loads(out).get("streams", []))


def extract_track(path, track, dest, duration=None):
    """
    Extract one audio track as 16 kHz mono FLAC (lossless, compact to upload).

    With `duration`, only that much audio from the start of the file is kept.
    """
    limit = ["-t", str(duration)] if duration else []
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(path), *limit,
         "-map", f"0:a:{track}", "-ac", "1", "-ar", "16000", "-c:a", "flac", str(dest)],
        check=True,
    )


def run_local(chunks, speakers, model, language, device, compute_type, telemetry=None,
              subtitle_timing=False):
    """Transcribe sequentially, reusing one model without hogging the laptop."""
    telemetry = telemetry if telemetry is not None else Telemetry()
    results = []
    models = {}
    for i, chunk in enumerate(chunks, start=1):
        click.echo(
            f"Transcribing chunk {i}/{len(chunks)} for {speakers[chunk.track]} locally "
            f"(model: {model}, device: {device})..."
        )
        with telemetry.span("local_transcription", track=chunk.track + 1,
                            payload_bytes=len(chunk.audio)) as span:
            span.set_attribute("chunk", i)
            span.set_attribute("audio_start_seconds", chunk.start)
            span.set_attribute("audio_seconds", chunk.end - chunk.start)
            if chunk.speech_seconds is not None:
                span.set_attribute("speech_seconds", chunk.speech_seconds)
            results.append(transcribe_audio(
                chunk.audio, model, language, device, compute_type, None, model_cache=models,
                subtitle_timing=subtitle_timing,
            ))
    return results


def run_modal(chunks, model, language, gpu, telemetry=None, workers=2, subtitle_timing=False):
    """Use HTTPS Servers: Modal Function arguments/results retain data for 7 days."""
    if not chunks:
        return []
    if workers < 1:
        raise ValueError("Modal worker count must be at least one")
    import secrets
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack

    import httpx
    import modal

    telemetry = telemetry if telemetry is not None else Telemetry()
    if not hasattr(modal.App, "server"):
        raise click.ClickException("The Modal backend requires Modal Server support (modal>=1.7).")

    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    image = modal.Image.from_registry(
        MODAL_BASE_IMAGE, add_python=python_version
    ).pip_install("faster-whisper", "av<19").env({
        "HF_HUB_DISABLE_PROGRESS_BARS": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
    })

    app = modal.App(MODAL_APP_NAME, include_source=False)
    cache = modal.Volume.from_name(MODAL_CACHE_VOLUME, create_if_missing=True)
    token = secrets.token_urlsafe(32)
    transcribe = transcribe_audio
    cache_dir = MODAL_CACHE_DIR
    worker_count = min(workers, len(chunks))

    @app.server(
        image=image,
        gpu=gpu,
        cpu=2,
        memory=8192,
        volumes={MODAL_CACHE_DIR: cache},
        secrets=[modal.Secret.from_dict({"TRANSCRIBE_TOKEN": token})],
        min_containers=worker_count,
        max_containers=worker_count,
        target_concurrency=1,
        max_concurrency=1,
        scaledown_window=60,
        startup_timeout=600,
        exit_grace_period=3600,
        # Modal proxy auth requires a separately provisioned Proxy Token.
        # Instead, enforce a fresh bearer token in the HTTP handler below.
        unauthenticated=True,
        serialized=True,
        include_source=False,
        enable_memory_snapshot=False,
    )
    class TranscriptionServer:
        @modal.enter()
        def start(self):
            import hmac
            import json
            import os
            import threading
            import time
            import uuid
            from http.server import BaseHTTPRequestHandler, HTTPServer

            expected_auth = "Bearer " + os.environ["TRANSCRIBE_TOKEN"]
            state = {"models": {}, "committed": False, "worker_id": uuid.uuid4().hex}

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    # Request headers, payloads and transcripts must never enter logs.
                    pass

                def reply(self, status, value):
                    body = json.dumps(value, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)

                def authorized(self):
                    if hmac.compare_digest(self.headers.get("Authorization", ""), expected_auth):
                        return True
                    self.reply(401, {"error": "Unauthorized"})
                    return False

                def do_GET(self):
                    if self.authorized():
                        self.reply(200 if self.path == "/health" else 404, {})

                def do_POST(self):
                    if not self.authorized():
                        return
                    if self.path != "/transcribe":
                        self.reply(404, {"error": "Not found"})
                        return
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                    except ValueError:
                        self.reply(400, {"error": "Invalid Content-Length"})
                        return
                    if not 0 < length <= 256 * 1024 * 1024:
                        self.reply(413, {"error": "Audio must be between 1 byte and 256 MiB"})
                        return
                    started = time.monotonic()
                    timings = {}
                    try:
                        audio = self.rfile.read(length)
                        timings["upload_read_seconds"] = time.monotonic() - started
                        if len(audio) != length:
                            self.reply(400, {"error": "Incomplete audio upload"})
                            return
                        segments = transcribe(
                            audio, model, language, "cuda", "float16", cache_dir,
                            model_cache=state["models"], timings=timings,
                            subtitle_timing=subtitle_timing,
                        )
                        del audio
                        timings["cache_commit_seconds"] = 0.0
                        if not state["committed"]:
                            commit_started = time.monotonic()
                            cache.commit()
                            timings["cache_commit_seconds"] = time.monotonic() - commit_started
                            state["committed"] = True
                    except Exception as exc:
                        # Do not log exception messages: a decoder could include input data.
                        kind = type(exc).__name__
                        print(f"Transcription failed ({kind})", flush=True)
                        self.reply(500, {"error": f"Transcription failed ({kind})"})
                        return
                    self.reply(200, {
                        "segments": segments,
                        "elapsed_seconds": time.monotonic() - started,
                        "worker_id": state["worker_id"],
                        "timings": timings,
                    })

            class Server(HTTPServer):
                def handle_error(self, _request, _client_address):
                    print("HTTP request failed; payload and traceback suppressed", flush=True)

            self.httpd = Server(("0.0.0.0", 8000), Handler)
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

        @modal.exit()
        def stop(self):
            if hasattr(self, "httpd"):
                self.httpd.shutdown()
                self.httpd.server_close()

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "audio/flac"}

    def request(url, audio=None, chunk=None, index=None):
        stage = "modal_request" if audio is not None else "modal_readiness"
        with telemetry.span(stage, track=chunk.track + 1 if chunk else None,
                            payload_bytes=len(audio) if audio else 0) as span:
            if chunk is not None:
                span.set_attribute("chunk", index)
                span.set_attribute("audio_start_seconds", chunk.start)
                span.set_attribute("audio_seconds", chunk.end - chunk.start)
                if chunk.speech_seconds is not None:
                    span.set_attribute("speech_seconds", chunk.speech_seconds)
            deadline = time.monotonic() + 600
            registration_deadline = time.monotonic() + 30
            retries = 0
            while True:
                # HTTPX can read an early rejection even if the proxy closes
                # the socket before the audio upload finishes.
                with client.stream(
                    "POST" if audio is not None else "GET",
                    url, content=audio, headers=headers,
                ) as response:
                    # Only retry explicit rejections, never an ambiguous failed transcription.
                    retryable = response.status_code in (429, 503) or (
                        audio is None and response.status_code == 404
                        and time.monotonic() < registration_deadline
                    )
                    if retryable and time.monotonic() < deadline:
                        retries += 1
                        span.set_attribute("admission_retries", retries)
                        response.close()
                        time.sleep(2)
                        continue
                    if response.status_code != 200:
                        raise click.ClickException(
                            f"Modal Server returned HTTP {response.status_code}; not retried"
                        )
                    response.read()
                    result = response.json()
                    if chunk is not None:
                        span.set_attribute("worker_elapsed_seconds", result["elapsed_seconds"])
                        span.set_attribute("worker_id", result["worker_id"])
                        for key in (
                            "model_cache_hit", "model_load_seconds", "transcribe_setup_seconds",
                            "segment_generation_seconds", "upload_read_seconds",
                            "cache_commit_seconds",
                        ):
                            span.set_attribute(key, result["timings"][key])
                    return result

    class TracedAppContext:
        def __enter__(self):
            self.context = app.run()
            return self.context.__enter__()

        def __exit__(self, *exc):
            with telemetry.span("modal_context_cleanup"):
                return self.context.__exit__(*exc)

    click.echo(
        f"Transcribing {len(chunks)} chunk(s) via {worker_count} zero-retention Modal worker(s) "
        f"(model: {model}, gpu: {gpu})..."
    )
    with ExitStack() as stack:
        client = stack.enter_context(httpx.Client(
            timeout=3600,
            limits=httpx.Limits(max_connections=worker_count, max_keepalive_connections=worker_count),
        ))
        with telemetry.span("modal_startup"):
            stack.enter_context(modal.enable_output())
            stack.enter_context(TracedAppContext())
            click.echo(f"Modal app: {app.app_id}")
            url = TranscriptionServer.get_url()
            if not url or not url.startswith("https://"):
                raise click.ClickException("Modal did not provide an HTTPS Server URL; no audio uploaded.")
            request(url.rstrip("/") + "/health")
        started = time.monotonic()
        try:
            # Start the largest speech jobs first to reduce the final slow-worker tail.
            jobs = sorted(
                enumerate(chunks),
                key=lambda item: (
                    item[1].speech_seconds if item[1].speech_seconds is not None
                    else item[1].end - item[1].start
                ),
                reverse=True,
            )

            def transcribe_chunk(item):
                index, chunk = item
                return index, request(
                    url.rstrip("/") + "/transcribe", chunk.audio, chunk, index + 1
                )

            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                completed = list(pool.map(transcribe_chunk, jobs))
            results = [result for _index, result in sorted(completed)]
            for i, result in enumerate(results, start=1):
                click.echo(f"  Chunk {i}: {result['elapsed_seconds']:.1f}s on worker")
            return [result["segments"] for result in results]
        finally:
            with telemetry.span("modal_shutdown"):
                app.stop()
            click.echo(f"Modal processing wall time: {time.monotonic() - started:.1f}s; app stopped.")


def label_segments(per_track, speakers):
    segments = sorted(
        (start, end, speakers[i], text)
        for i, track_segments in enumerate(per_track)
        for start, end, text in track_segments
    )
    return [
        {"start": start, "end": end, "speaker": speaker, "text": text}
        for start, end, speaker, text in segments
    ]


def merge_turns(per_track, speakers, max_gap):
    """Interleave segments and join consecutive speech into readable paragraphs."""
    turns = []
    for segment in label_segments(per_track, speakers):
        last = turns[-1] if turns else None
        if (last and last["speaker"] == segment["speaker"]
                and segment["start"] - last["end"] <= max_gap):
            last["text"] += " " + segment["text"]
            last["end"] = max(last["end"], segment["end"])
        else:
            turns.append(segment)
    return turns


def format_clock(seconds, long_form):
    seconds = int(seconds)
    h, m, s = seconds // 3600, (seconds % 3600) // 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if long_form else f"{m:02d}:{s:02d}"


def format_srt_time(seconds):
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def render(turns, fmt):
    if fmt == "json":
        return json.dumps(turns, ensure_ascii=False, indent=2) + "\n"
    if fmt == "srt":
        # MP4 timed text truncates overlapping cues. Split at every boundary
        # and display all active speakers together instead of losing text.
        events = {}
        for i, turn in enumerate(turns):
            start, end = (round(turn[key] * 1000) for key in ("start", "end"))
            if end <= start:
                raise ValueError("Subtitle cues must have positive duration")
            events.setdefault(start, []).append((i, True))
            events.setdefault(end, []).append((i, False))
        boundaries = sorted(events)
        active = set()
        cues = []
        for start, end in zip(boundaries, boundaries[1:]):
            for i, entering in events[start]:
                if entering:
                    active.add(i)
                else:
                    active.discard(i)
            if active:
                text = "\n".join(
                    f"{turns[i]['speaker']}: {turns[i]['text']}" for i in sorted(active)
                )
                cues.append(
                    f"{len(cues) + 1}\n{format_srt_time(start / 1000)} --> "
                    f"{format_srt_time(end / 1000)}\n{text}\n\n"
                )
        return "".join(cues)
    long_form = bool(turns) and turns[-1]["start"] >= 3600
    return "".join(
        f"[{format_clock(t['start'], long_form)}] {t['speaker']}: {t['text']}\n" for t in turns
    )


def validate_output_path(candidate, protected_paths, message):
    for protected in protected_paths:
        if candidate.resolve() == protected.resolve() or (
            candidate.exists() and protected.exists() and candidate.samefile(protected)
        ):
            raise click.ClickException(message)


@click.command()
@click.argument('input_file', type=click.Path(exists=True, readable=True, dir_okay=False))
@click.option('--speakers', '-s', default=None,
              help='Comma-separated speaker names, one per audio track, in track order '
                   '(default: "Speaker 1,Speaker 2,...")')
@click.option('--output', '-o', default=None, type=click.Path(dir_okay=False),
              help='Output file path (default: INPUT_FILE with ".transcript.FORMAT" as extension)')
@click.option('--format', 'fmt', default="txt", type=click.Choice(['txt', 'srt', 'json']),
              help='Output format (default: txt)')
@click.option('--trace-output', default=None, type=click.Path(dir_okay=False),
              help='Save complete OpenTelemetry spans as local JSON (default: memory only)')
@click.option('--subtitle-output', default=None, type=click.Path(dir_okay=False),
              help='Also save word-aligned SRT subtitles; match the input basename for VLC')
@click.option('--backend', default="local", type=click.Choice(['local', 'modal']),
              help='Where to run the model: on this machine, or on a Modal GPU (default: local)')
@click.option('--model', default="large-v3",
              help='faster-whisper model name (default: large-v3)')
@click.option('--language', '-l', default=None,
              help='Language code, for example "fr" or "en" (default: auto-detect per track)')
@click.option('--device', default="auto", type=click.Choice(['auto', 'cpu', 'cuda', 'mps']),
              help='Device for the local backend. "mps" is the experimental Apple Silicon GPU '
                   'backend; opt-in because speed and quality vary (default: auto)')
@click.option('--compute-type', default="auto",
              type=click.Choice(['auto', 'float16', 'float32', 'int8']),
              help='Compute type for the local backend (default: auto)')
@click.option('--gpu', default="L4",
              help='GPU type for the Modal backend (default: L4)')
@click.option('--workers', default=2, show_default=True, type=click.IntRange(min=1),
              help='Maximum parallel Modal GPU workers; more workers can increase cost')
@click.option('--chunking/--no-chunking', default=True, show_default=True,
              help='Detect speech locally with Silero and skip silent tracks')
@click.option('--chunk-seconds', default=120.0, show_default=True,
              type=click.FloatRange(min=1, max=MAX_CHUNK_SECONDS),
              help='Target speech seconds per chunk; split at pauses, with a 5-minute '
                   'unpadded elapsed cap (ignored with --no-chunking)')
@click.option('--max-gap', default=3.0, type=float,
              help='Start a new paragraph when the same speaker pauses longer than this, '
                   'in seconds (default: 3.0)')
@click.option('--duration', '-t', default=None,
              help='Only process this much audio from the start of the file, in seconds '
                   'or as [HH:]MM:SS, for example "120" or "5:00". Useful for a quick test '
                   '(default: the whole file)')
def cli(input_file, speakers, output, fmt, backend, model, language, device, compute_type,
        gpu, max_gap, duration, trace_output, subtitle_output, workers, chunking, chunk_seconds):
    """
    Transcribe a multi-track recording into one speaker-labeled transcript.

    INPUT_FILE: Audio or video file with one speaker per audio track

    Local Silero VAD groups speech from each track into coarse chunks, targeting
    two minutes of speech with at most five minutes of unpadded elapsed audio.
    Chunks keep internal silences and up to 400 ms of non-overlapping edge padding.
    A continuous utterance may require a forced cut at the five-minute limit.
    Original timestamps and track speaker labels are restored before merging.
    Use `--no-chunking` for whole-track transcription.
    SRT output uses word alignment for short cues, split at pauses, rather than
    coarse segment timestamps. Overlapping speakers share a cue so MP4 timed
    text does not truncate captions. Alignment adds inference work for SRT output.
    Use `--subtitle-output call.srt` alongside call.m4a for a VLC sidecar while
    keeping a readable transcript. Audio-only playback may need a video track
    to display captions. QuickTime requires embedded subtitles instead.

    With `--backend modal`, audio is sent over authenticated HTTPS to
    zero-retention Servers in your own Modal account (run `modal setup` once).
    Only model weights are cached. Audio uses temporary files, transcripts are
    returned directly, and the app is stopped afterward. Modal retains
    operational metadata and logs, but this script does not log payloads.
    At most `--workers` GPUs run concurrently (default: 2), and each worker
    reuses its loaded model across chunks. Local transcription stays sequential.

    Client-side OpenTelemetry spans, payload sizes and admission retry counts
    are held only in memory and summarized on stderr, including on failure. Telemetry
    contains no audio, transcript text, speaker names, paths or credentials.
    Modal requests include anonymous worker IDs and separate model loading,
    transcription setup, segment generation, upload reading and cache commit timings.
    Segment generation includes encoder/decoder work, not pure GPU kernel time.
    No telemetry is sent to a collector. Use `--trace-output PATH` to explicitly
    save the complete spans, including trace IDs and parent links, as local JSON.

    Example:

        audio-transcribe-tracks.py call.m4a -s "Alice,Bob" -l fr --backend modal

    Quick test on the first two minutes:

        audio-transcribe-tracks.py call.m4a -s "Alice,Bob" -l fr -t 2:00
    """
    telemetry = Telemetry()
    trace_path = None
    try:
        input_path = Path(input_file)
        output_path = Path(output) if output else input_path.with_suffix(f".transcript.{fmt}")
        validate_output_path(
            output_path, [input_path], "Output must not overwrite the source recording."
        )
        protected_paths = [input_path, output_path]
        subtitle_path = Path(subtitle_output) if subtitle_output is not None else None
        if subtitle_path is not None:
            validate_output_path(
                subtitle_path, protected_paths,
                "Subtitle output must not overwrite the source or transcript.",
            )
            protected_paths.append(subtitle_path)
        if trace_output is not None:
            candidate = Path(trace_output)
            validate_output_path(
                candidate, protected_paths,
                "Trace output must not overwrite the source or transcript or subtitles.",
            )
            trace_path = candidate

        with telemetry.span("probe"):
            track_count = count_audio_tracks(input_path)
        if track_count == 0:
            raise click.ClickException(f"No audio track found in {input_path}")

        if speakers:
            names = [n.strip() for n in speakers.split(",") if n.strip()]
            if len(names) != track_count:
                raise click.ClickException(
                    f"{input_path.name} has {track_count} audio track(s) "
                    f"but {len(names)} speaker name(s) were given"
                )
        else:
            names = [f"Speaker {i + 1}" for i in range(track_count)]

        scope = f" (first {duration} only)" if duration else ""
        click.echo(f"Extracting {track_count} audio track(s) from: {input_path}{scope}")
        chunks = []
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(track_count):
                dest = Path(tmp) / f"track{i + 1}.flac"
                with telemetry.span("extract", track=i + 1) as span:
                    extract_track(input_path, i, dest, duration)
                    span.set_attribute("payload_bytes", dest.stat().st_size)
                try:
                    chunks.extend(prepare_chunks(
                        dest, i, Path(tmp), telemetry,
                        target_seconds=chunk_seconds, chunking=chunking,
                    ))
                finally:
                    dest.unlink(missing_ok=True)

        click.echo(f"Prepared {len(chunks)} chunk(s) from {track_count} track(s).")
        subtitle_timing = fmt == "srt" or subtitle_path is not None
        telemetry.root.set_attribute("subtitle_word_alignment", subtitle_timing)
        if backend == "modal":
            results = run_modal(
                chunks, model, language, gpu, telemetry=telemetry, workers=workers,
                subtitle_timing=subtitle_timing,
            )
        else:
            results = run_local(
                chunks, names, model, language, device, compute_type, telemetry=telemetry,
                subtitle_timing=subtitle_timing,
            )

        with telemetry.span("restore_timestamps"):
            per_track = restore_chunk_timestamps(chunks, results, track_count)
        for name, track_segments in zip(names, per_track):
            click.echo(f"  {name}: {len(track_segments)} segments")

        with telemetry.span("merge"):
            turns = merge_turns(per_track, names, max_gap)
            cues = label_segments(per_track, names) if fmt == "srt" or subtitle_path else []
        with telemetry.span("write"):
            output_path.write_text(render(cues if fmt == "srt" else turns, fmt), encoding="utf-8")
            if subtitle_path is not None:
                subtitle_path.write_text(render(cues, "srt"), encoding="utf-8")
        click.echo(f"✅ Transcription complete! {len(turns)} turns saved to: {output_path}")
    except click.ClickException:
        telemetry.root.set_status(StatusCode.ERROR)
        raise
    except Exception as e:
        telemetry.root.set_status(StatusCode.ERROR)
        click.echo(f"❌ Error: {str(e)}", err=True)
        raise click.Abort()
    finally:
        failing = sys.exc_info()[0] is not None
        try:
            telemetry.report(trace_path)
        except OSError as exc:
            message = f"Could not write trace output: {exc}"
            if failing:
                click.echo(f"Error: {message}", err=True)
            else:
                raise click.ClickException(message) from exc


if __name__ == '__main__':
    cli()
