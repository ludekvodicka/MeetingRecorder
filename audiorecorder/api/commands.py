"""Commands of the local API. They run on the Qt main thread, against the main window.

A command never opens a dialog: the person at the desk did not ask for it, and a modal
dialog would hold the request until somebody clicks. Every refusal is an ApiError instead.
"""

import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PyQt6.QtCore import QTimer

from audiorecorder import secrets
from audiorecorder.api.server import ApiError
from audiorecorder.config import DEFAULTS, save_config
from audiorecorder.recordings.manager import SLIDES, RecordingManager
from audiorecorder.roombuffer.clips import ClipRequest, linked_clip_from_recording, read_sidecar
from audiorecorder.roombuffer.protocol import format_utc, parse_utc, utc_now
from audiorecorder.roombuffer.storage import list_segments
from audiorecorder.roombuffer.timeline import activity as buffer_activity_report
from audiorecorder.slides.store import INDEX as SLIDES_INDEX
from audiorecorder.slides.store import LEGACY_SUFFIX
from audiorecorder.subtitles.speaker_document import resolve_speaker
from audiorecorder.version import __version__

# The settings the API may change, with the values Settings offers for each.
SETTINGS = {
    "language": ("cs", "en", "auto"),
    "translation_target": ("en", "cs"),
    "enable_translation": bool,
    "auto_transcribe": bool,
}
# Characters Windows refuses in a file name; the other systems refuse a subset of them.
FORBIDDEN_NAME_CHARACTERS = set('<>:"/\\|?*')
QUIT_DELAY_MS = 200
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)([dhms])", re.IGNORECASE)
_LOCAL_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


class RemoteControl:
    def __init__(self, window):
        self._window = window
        self._routes = {
            ("GET", "/v1/status"): self.status,
            ("GET", "/v1/live"): self.live,
            ("POST", "/v1/capture/start"): self.start_capture,
            ("POST", "/v1/capture/stop"): self.stop_capture,
            ("POST", "/v1/capture/retry-stop"): self.retry_stop,
            ("POST", "/v1/capture/mute"): self.mute,
            ("POST", "/v1/capture/toggles"): self.toggles,
            ("GET", "/v1/recordings"): self.recordings,
            ("GET", "/v1/recordings/get"): self.recording,
            ("POST", "/v1/recordings/transcribe"): self.transcribe,
            ("POST", "/v1/recordings/summarize"): self.summarize,
            ("POST", "/v1/recordings/import"): self.import_audio,
            ("POST", "/v1/recordings/rename"): self.rename,
            ("POST", "/v1/recordings/move"): self.move,
            ("POST", "/v1/recordings/delete"): self.delete,
            ("POST", "/v1/dictation"): self.dictation,
            ("GET", "/v1/settings"): self.settings,
            ("POST", "/v1/settings"): self.change_settings,
            ("GET", "/v1/buffer/status"): self.buffer_status,
            ("GET", "/v1/buffer/activity"): self.buffer_activity,
            ("POST", "/v1/buffer/clip"): self.buffer_clip,
            ("GET", "/v1/buffer/job"): self.buffer_job,
            ("POST", "/v1/buffer/pause"): self.buffer_pause,
            ("POST", "/v1/buffer/resume"): self.buffer_resume,
            ("POST", "/v1/window/show"): self.show_window,
            ("POST", "/v1/app/quit"): self.quit,
        }

    def handle(self, method, path, query, body):
        route = self._routes.get((method, path))
        if route is not None:
            return route(query, body)
        if any(known == path for _, known in self._routes):
            raise ApiError(405, "method_not_allowed", f"{method} is not allowed on {path}.")
        raise ApiError(404, "not_found", f"There is no endpoint {path}.")

    # --- State ---

    def status(self, query, body):
        window = self._window
        controller = window._lifecycle.controller
        capture = window._capture
        elapsed = (time.time() - window._recording_start_time
                   if window._is_recording and window._recording_start_time else None)
        return {
            "version": __version__,
            "capture": {
                "state": controller.state,
                "recording": window._is_recording,
                "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
                "muted": capture.mic_muted if capture is not None else None,
                "meeting_title": window._meeting_title or None,
                "system_source": capture.active_system_source if capture is not None else None,
                "microphone": capture.active_mic_source if capture is not None else None,
                "saving": len(window._active_encoders) + len(window._encoder_queue),
            },
            "toggles": self._toggle_states(),
            "dictation": window._dictation_active,
            "processing": [
                {"recording": self._id(path), "kind": kind}
                for path, kind in window._busy_kinds.items()
            ],
            "busy_reason": window.busy_reason(),
            "output_dir": window.config["output_dir"],
        }

    def live(self, query, body):
        """What live subtitles and speaker labels heard so far in the running recording."""
        window = self._window
        engine = window._subtitle_engine
        subtitles = [
            {"time": stamp, "text": original, "translation": translation or None}
            for stamp, original, translation in (engine.transcript() if engine else ())
        ]
        timed = list(window._speaker_segments)
        for speaker_engine in (window._mic_speaker_engine, window._remote_speaker_engine):
            if speaker_engine is not None:
                timed.extend(speaker_engine.timed_speaker_transcript())
        timed.sort(key=lambda line: line[0])
        speakers = [
            {"time": stamp, "speaker": resolve_speaker(speaker, window._speaker_name_map),
             "text": text}
            for _, stamp, speaker, text in timed
        ]
        return {"recording": window._is_recording, "subtitles": subtitles, "speakers": speakers}

    # --- Capture ---

    def start_capture(self, query, body):
        problem = self._window.start_recording()
        if problem == "dictation":
            raise ApiError(409, "dictation_active", "Turn dictation off before recording.")
        if problem == "busy":
            raise ApiError(409, "cannot_start", self._cannot_start_reason())
        if problem is not None:
            raise ValueError(f"unknown start problem: {problem}")
        return {"state": self._window._lifecycle.controller.state}

    def _cannot_start_reason(self):
        window = self._window
        controller = window._lifecycle.controller
        if controller.closing:
            return "The application is closing."
        if controller.state not in ("idle", "start-pending"):
            return f"A recording is already {controller.state}."
        return "Three recordings are still being saved; wait until one finishes."

    def stop_capture(self, query, body):
        controller = self._window._lifecycle.controller
        if controller.state == "capture-unresolved":
            raise ApiError(409, "capture_unresolved",
                           "The last stop did not finish; call /v1/capture/retry-stop.")
        if controller.state not in ("starting", "recording", "end-grace", "stop-pending"):
            raise ApiError(409, "not_recording",
                           f"Nothing to stop, the state is {controller.state}.")
        self._window._stop_recording()
        return {"state": controller.state}

    def retry_stop(self, query, body):
        controller = self._window._lifecycle.controller
        if controller.state != "capture-unresolved":
            raise ApiError(409, "nothing_to_retry", f"The state is {controller.state}.")
        self._window._retry_capture_stop()
        return {"state": controller.state}

    def mute(self, query, body):
        muted = _bool(body, "muted")
        window = self._window
        if window._capture is None:
            raise ApiError(409, "not_recording", "The microphone mutes only during a recording.")
        if window._capture.mic_muted != muted:
            window._toggle_mute()
        return {"muted": window._capture.mic_muted}

    def toggles(self, query, body):
        window = self._window
        buttons = {
            "subtitles": (window._btn_rts, window._toggle_subtitles),
            "live_speakers": (window._btn_live_speakers, window._toggle_live_speakers),
            "slides": (window._btn_slides, window._toggle_slides),
        }
        unknown = set(body) - set(buttons)
        if unknown or not body:
            raise ApiError(400, "bad_request",
                           f"Give one or more of {', '.join(buttons)} as true or false.")
        wanted = {name: _bool(body, name) for name in body}
        for name, value in wanted.items():
            button, toggle = buttons[name]
            if value and not button.isEnabled():
                raise ApiError(409, "unavailable", f"{name}: {button.toolTip()}")
        for name, value in wanted.items():
            button, toggle = buttons[name]
            if button.isChecked() != value:
                button.setChecked(value)
                toggle()
        return {"toggles": self._toggle_states()}

    def _toggle_states(self):
        window = self._window
        return {
            "subtitles": window._btn_rts.isChecked(),
            "live_speakers": window._btn_live_speakers.isChecked(),
            "slides": window._btn_slides.isChecked(),
            "slides_available": window._btn_slides.isEnabled(),
        }

    # --- Recordings ---

    def recordings(self, query, body):
        limit = query.get("limit")
        try:
            limit = int(limit) if limit is not None else None
        except ValueError:
            raise ApiError(400, "bad_request", "limit must be a whole number.") from None
        found = self._scan()
        return {"recordings": [self._describe(recording) for recording in found[:limit]]}

    def recording(self, query, body):
        return {"recording": self._describe(self._find(query.get("recording")))}

    def transcribe(self, query, body):
        recording = self._find(body.get("recording"))
        problem = self._window.queue_transcription(recording.path)
        if problem == "no-api-key":
            raise ApiError(409, "no_api_key", "No Soniox API key is configured in Settings.")
        if problem is not None:
            self._refuse_processing(problem)
        return {"recording": self._describe(recording)}

    def summarize(self, query, body):
        recording = self._find(body.get("recording"))
        overwrite = _bool(body, "overwrite", default=False)
        problem = self._window.queue_summary(recording.path, overwrite=overwrite)
        if problem == "no-transcript":
            raise ApiError(409, "no_transcript", "Transcribe the recording first.")
        if problem == "summary-exists":
            raise ApiError(409, "summary_exists",
                           "A summary exists already; send overwrite: true to replace it.")
        if problem is not None:
            self._refuse_processing(problem)
        return {"recording": self._describe(recording)}

    @staticmethod
    def _refuse_processing(problem):
        if problem == "busy":
            raise ApiError(409, "busy", "This recording is already being processed.")
        if problem == "closing":
            raise ApiError(409, "closing", "The application is closing.")
        raise ValueError(f"unknown processing problem: {problem}")

    def import_audio(self, query, body):
        source = _text(body, "path")
        if not os.path.isabs(source) or not os.path.isfile(source):
            raise ApiError(400, "bad_request", f"No file at the absolute path {source}.")
        try:
            path = self._window.import_audio(
                source, overwrite=_bool(body, "overwrite", default=False))
        except FileExistsError:
            raise ApiError(409, "exists", "The file was added before; send overwrite: true "
                                          "to replace it.") from None
        # The library lists M4A files only, so another format is copied but not listed.
        listed = [recording for recording in self._scan() if recording.path == path]
        return {"path": path, "recording": self._describe(listed[0]) if listed else None}

    def rename(self, query, body):
        recording = self._find(body.get("recording"))
        name = _text(body, "name").strip()
        if (FORBIDDEN_NAME_CHARACTERS & set(name) or name.endswith(".")
                or any(ord(character) < 32 for character in name)):
            raise ApiError(400, "bad_request", f"{name!r} cannot be a file name.")
        self._refuse_busy(recording)
        path = self._transfer(lambda: self._window.rename_recording(recording.path, name))
        return {"recording": self._describe(self._find(path))}

    def move(self, query, body):
        recording = self._find(body.get("recording"))
        destination = _text(body, "destination")
        if not os.path.isabs(destination) or not os.path.isdir(destination):
            raise ApiError(400, "bad_request",
                           f"The destination must be an existing absolute folder: {destination}")
        self._refuse_busy(recording)
        path = self._transfer(lambda: self._window.move_recording(recording.path, destination))
        # Outside the output folder the library no longer lists it, so only its path is known.
        return {"path": path}

    def delete(self, query, body):
        recording = self._find(body.get("recording"))
        self._refuse_busy(recording)
        self._transfer(lambda: self._window.delete_recording(recording.path))
        return {"deleted": recording.path}

    def _refuse_busy(self, recording):
        if self._window.recording_busy(recording.path) is not None:
            raise ApiError(409, "busy", "This recording is being processed; wait until it ends.")

    @staticmethod
    def _transfer(operation):
        try:
            return operation()
        except FileExistsError as error:
            raise ApiError(409, "exists", str(error)) from None
        except (OSError, ValueError, RuntimeError) as error:
            raise ApiError(500, "file_error", str(error)) from None

    def _scan(self):
        return RecordingManager(self._window.config["output_dir"]).scan()

    def _find(self, reference):
        """The recording a client names: "latest", its id, its name or its absolute path."""
        if not isinstance(reference, str) or not reference.strip():
            raise ApiError(400, "bad_request", "Name the recording: latest, its id or its path.")
        found = self._scan()
        if reference == "latest":
            if not found:
                raise ApiError(404, "no_recordings", "There are no recordings yet.")
            return found[0]
        wanted = os.path.normcase(os.path.abspath(reference)) if os.path.isabs(reference) else None
        matches = [
            recording for recording in found
            if self._id(recording.path) == reference
            or (wanted is not None and os.path.normcase(os.path.abspath(recording.path)) == wanted)
        ] or [recording for recording in found if recording.name == reference]
        if not matches:
            raise ApiError(404, "unknown_recording", f"No recording {reference!r}.")
        if len(matches) > 1:
            raise ApiError(409, "ambiguous",
                           f"Several recordings are named {reference!r}; use the id.")
        return matches[0]

    def _id(self, path):
        """The path relative to the output folder, with forward slashes."""
        try:
            return Path(path).relative_to(self._window.config["output_dir"]).as_posix()
        except ValueError:
            return Path(path).as_posix()

    def _describe(self, recording):
        stem = os.path.splitext(recording.path)[0]
        outputs = set(recording.outputs)

        def output(suffix):
            return stem + suffix if suffix in outputs else None

        slides = None
        if SLIDES in outputs:
            slides = (os.path.join(recording.folder, SLIDES_INDEX) if recording.folder
                      else stem + LEGACY_SUFFIX)
        failure = self._window.recording_failure(recording.path)
        return {
            "id": self._id(recording.path),
            "name": recording.name,
            "path": recording.path,
            "folder": recording.folder or None,
            "date": recording.date.isoformat(timespec="seconds"),
            "duration_seconds": round(recording.duration_seconds, 1),
            "transcript": output(".md"),
            "summary": output(".summary.md"),
            "live_transcript": output(".live.md"),
            "speakers": output(".speakers.md"),
            "slides": slides,
            "transcription_status": recording.transcription_status or None,
            "processing": self._window.recording_busy(recording.path),
            "failure": {"kind": failure[0], "message": str(failure[1])} if failure else None,
            "room_buffer": recording.room,
        }

    # --- Room buffer ---

    def _require_buffer(self):
        service = getattr(self._window, "_room_buffer", None)
        if service is None or not service.supported:
            raise ApiError(
                409,
                "buffer_unsupported",
                "Room buffer is only supported on Windows.",
            )
        return service

    def buffer_status(self, query, body):
        service = self._require_buffer()
        st = service.status()
        cfg = self._window.config
        return {
            "state": st.state,
            "enabled": bool(cfg.get("room_buffer_enabled", False)),
            "mic": st.mic or None,
            "kept_seconds": st.kept_seconds,
            "size_bytes": st.size_bytes,
            "oldest": format_utc(st.oldest) if st.oldest else None,
            "paused_until": format_utc(st.paused_until) if st.paused_until else None,
            "last_audio_at": format_utc(st.last_audio_at) if st.last_audio_at else None,
            "last_speech_at": format_utc(st.last_speech_at) if st.last_speech_at else None,
            "started_at": format_utc(st.started_at) if st.started_at else None,
            "error": st.error or None,
            "gaps": [{"at": format_utc(g.at), "reason": g.reason} for g in st.gaps],
            "retention_hours": cfg.get("room_buffer_hours", DEFAULTS["room_buffer_hours"]),
            "max_transcribe_minutes": cfg.get(
                "room_buffer_max_transcribe_minutes",
                DEFAULTS["room_buffer_max_transcribe_minutes"],
            ),
        }

    def buffer_activity(self, query, body):
        service = self._require_buffer()
        now = service._clock() if hasattr(service, "_clock") else utc_now()
        last_raw = query.get("last")
        from_raw = query.get("from")
        to_raw = query.get("to")
        if last_raw is not None and (from_raw is not None or to_raw is not None):
            raise ApiError(400, "bad_range", "Give either last or from/to, not both.")
        if to_raw is not None and from_raw is None:
            raise ApiError(400, "bad_range", "to requires from.")
        if from_raw is not None:
            start = _parse_moment(from_raw, now)
            end = _parse_moment(to_raw, now) if to_raw is not None else now
        else:
            duration = _parse_duration(last_raw if last_raw is not None else "3h")
            end = now
            start = now - duration
        if end <= start:
            raise ApiError(400, "bad_range", "The end of the range must be after its start.")
        report = buffer_activity_report(service.folder, start, end)
        return {
            "start": format_utc(report.start),
            "end": format_utc(report.end),
            "threshold_dbfs": round(report.threshold_dbfs, 1),
            "covered": [
                {
                    "start": format_utc(item.start),
                    "end": format_utc(item.end),
                    "seconds": round(item.seconds, 1),
                }
                for item in report.covered
            ],
            "gaps": [
                {
                    "start": format_utc(gap.start),
                    "end": format_utc(gap.end),
                    "seconds": round(gap.seconds, 1),
                    "reason": gap.reason,
                }
                for gap in report.gaps
            ],
            "speech": [
                {
                    "start": format_utc(block.start),
                    "end": format_utc(block.end),
                    "seconds": round(block.seconds, 1),
                    "peak_dbfs": block.peak_dbfs,
                }
                for block in report.speech
            ],
        }

    def buffer_clip(self, query, body):
        service = self._require_buffer()
        now = service._clock() if hasattr(service, "_clock") else utc_now()
        last_raw = body.get("last")
        from_raw = body.get("from")
        to_raw = body.get("to")
        extend_raw = body.get("extend")
        after_raw = body.get("after")
        transcribe = _bool(body, "transcribe", default=False)
        allow_long = _bool(body, "allow_long", default=False)

        selectors = sum(x is not None for x in (last_raw, from_raw, extend_raw, after_raw))
        if selectors != 1:
            raise ApiError(
                400, "bad_range", "Specify exactly one of last, from, extend, or after."
            )
        if to_raw is not None and from_raw is None:
            raise ApiError(400, "bad_range", "to requires from.")

        if last_raw is not None:
            last_delta = _parse_duration(last_raw)
            requested_seconds = last_delta.total_seconds()
            request = ClipRequest(
                last=last_delta,
                transcribe=transcribe,
                allow_long=allow_long,
                origin="api",
            )
        elif from_raw is not None:
            start = _parse_moment(from_raw, now)
            end = _parse_moment(to_raw, now) if to_raw is not None else None
            effective_end = end if end is not None else now
            if effective_end <= start:
                raise ApiError(400, "bad_range", "The end of the range must be after its start.")
            requested_seconds = (effective_end - start).total_seconds()
            request = ClipRequest(
                start=start,
                end=end,
                transcribe=transcribe,
                allow_long=allow_long,
                origin="api",
            )
        elif extend_raw is not None:
            ref_str, dur_raw = _parse_extend_spec(extend_raw)
            duration = _parse_duration(dur_raw)
            rec = self._find(ref_str)
            linked = linked_clip_from_recording(rec.path, self._id(rec.path))
            if linked is None:
                raise ApiError(
                    409,
                    "not_a_buffer_clip",
                    f"Recording {ref_str!r} is not a room buffer clip.",
                )
            segments = list_segments(service.folder)
            if not segments or linked.actual_start <= segments[0].start:
                raise ApiError(
                    409,
                    "no_earlier_audio",
                    "No earlier audio is retained before that clip.",
                )
            requested_seconds = duration.total_seconds()
            request = ClipRequest(
                extend=(ref_str, duration),
                linked=linked,
                transcribe=transcribe,
                allow_long=allow_long,
                origin="api",
            )
        else:
            if not isinstance(after_raw, str) or not after_raw.strip():
                raise ApiError(400, "bad_range", "after must name a recording reference.")
            rec = self._find(after_raw)
            linked = linked_clip_from_recording(rec.path, self._id(rec.path))
            if linked is None:
                raise ApiError(
                    409,
                    "not_a_buffer_clip",
                    f"Recording {after_raw!r} is not a room buffer clip.",
                )
            if linked.actual_end >= now:
                raise ApiError(
                    409,
                    "no_later_audio",
                    "No later audio is available after that clip yet.",
                )
            if service.status().state != "recording":
                segments = list_segments(service.folder)
                if not segments or linked.actual_end >= segments[-1].end:
                    raise ApiError(
                        409,
                        "no_later_audio",
                        "No later audio is retained after that clip.",
                    )
            requested_seconds = (now - linked.actual_end).total_seconds()
            request = ClipRequest(
                after=after_raw,
                linked=linked,
                transcribe=transcribe,
                allow_long=allow_long,
                origin="api",
            )

        if transcribe:
            if not secrets.get_api_key():
                raise ApiError(409, "no_api_key", "No Soniox API key is configured in Settings.")
            max_minutes = int(
                self._window.config.get(
                    "room_buffer_max_transcribe_minutes",
                    DEFAULTS["room_buffer_max_transcribe_minutes"],
                )
            )
            if requested_seconds > max_minutes * 60 and not allow_long:
                raise ApiError(
                    409,
                    "too_long",
                    f"Requested clip is {requested_seconds / 60:.1f} min, over the "
                    f"{max_minutes} min limit; pass allow_long: true to transcribe it.",
                )

        job = self._window.submit_clip(request)
        return {"job": self._job_summary(job)}

    def buffer_job(self, query, body):
        self._require_buffer()
        job_id = query.get("id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise ApiError(400, "bad_request", "Pass id to query a clip job.")
        job = self._window._clips.get(job_id)
        if job is None:
            raise ApiError(404, "unknown_job", f"No clip job {job_id!r}.")
        return self._describe_job(job)

    def buffer_pause(self, query, body):
        service = self._require_buffer()
        now = service._clock() if hasattr(service, "_clock") else utc_now()
        until_raw = body.get("until")
        minutes_raw = body.get("minutes")
        if until_raw is not None and minutes_raw is not None:
            raise ApiError(400, "bad_request", "Give either minutes or until, not both.")
        if until_raw is not None:
            until = _parse_moment(until_raw, now)
            if until <= now:
                raise ApiError(400, "bad_request", "until must be in the future.")
        else:
            if minutes_raw is None:
                minutes_raw = 60
            if isinstance(minutes_raw, bool) or not isinstance(minutes_raw, (int, float)):
                raise ApiError(400, "bad_request", "minutes must be a positive number.")
            if minutes_raw <= 0:
                raise ApiError(400, "bad_request", "minutes must be greater than zero.")
            until = now + timedelta(minutes=float(minutes_raw))
        service.pause(until)
        return self.buffer_status(query, {})

    def buffer_resume(self, query, body):
        service = self._require_buffer()
        service.resume()
        return self.buffer_status(query, {})

    @staticmethod
    def _job_summary(job):
        return {
            "id": job.id,
            "state": job.state,
            "error": job.error or None,
            "error_code": job.error_code or None,
        }

    def _describe_job(self, job):
        recording_desc = None
        sidecar = job.sidecar
        if job.recording is not None:
            if sidecar is None:
                sidecar = read_sidecar(job.recording)
            target_norm = os.path.normcase(os.path.abspath(str(job.recording)))
            for rec in self._scan():
                if os.path.normcase(os.path.abspath(rec.path)) == target_norm:
                    recording_desc = self._describe(rec)
                    break
        sidecar = sidecar or {}
        actual = sidecar.get("actual")
        started_at = sidecar.get("started_at") or (
            actual.get("start") if isinstance(actual, dict) else None
        )
        return {
            "job": self._job_summary(job),
            "recording": recording_desc,
            "started_at": started_at,
            "actual": actual,
            "snap": sidecar.get("snap"),
            "truncated_at_oldest": bool(sidecar.get("truncated_at_oldest", False)),
            "gaps": sidecar.get("gaps", []),
            "offsets": sidecar.get("offsets", []),
            "linked_to": sidecar.get("linked_to"),
            "relation": sidecar.get("relation"),
        }

    # --- Dictation, settings, application ---

    def dictation(self, query, body):
        window = self._window
        if _bool(body, "active"):
            problem = window.start_dictation()
            if problem is not None:
                raise ApiError(409, "dictation_unavailable", f"{problem[0]}: {problem[1]}")
        elif window._dictation_active:
            window._stop_dictation()
        return {"dictation": window._dictation_active}

    def settings(self, query, body):
        config = self._window.config
        return {
            "settings": {key: config.get(key) for key in SETTINGS},
            "allowed": {key: "boolean" if allowed is bool else list(allowed)
                        for key, allowed in SETTINGS.items()},
            "soniox_key_configured": bool(secrets.get_api_key()),
        }

    def change_settings(self, query, body):
        unknown = set(body) - set(SETTINGS)
        if unknown or not body:
            raise ApiError(400, "bad_request",
                           f"Only these settings can be changed: {', '.join(SETTINGS)}.")
        for key, value in body.items():
            allowed = SETTINGS[key]
            if allowed is bool:
                _bool(body, key)
            elif value not in allowed:
                raise ApiError(400, "bad_request", f"{key} must be one of {', '.join(allowed)}.")
        window = self._window
        window.config.update(body)
        save_config(window.config)
        window._update_cost_strip()
        return self.settings(query, {})

    def show_window(self, query, body):
        window = self._window
        window.showNormal()
        window.raise_()
        window.activateWindow()
        return {}

    def quit(self, query, body):
        state = self._window._lifecycle.controller.state
        if state != "idle":
            raise ApiError(409, "recording", f"Stop the recording first; the state is {state}.")
        # After the answer is on its way: quitting stops this server.
        QTimer.singleShot(QUIT_DELAY_MS, self._window.quit_without_prompt)
        return {}


def _bool(body, key, default=None):
    value = body.get(key, default)
    if type(value) is not bool:
        raise ApiError(400, "bad_request", f"{key} must be true or false.")
    return value


def _text(body, key):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "bad_request", f"{key} must be a non-empty string.")
    return value


def _parse_extend_spec(value):
    if isinstance(value, dict):
        ref = value.get("recording")
        duration = value.get("duration")
    elif isinstance(value, list) and len(value) == 2:
        ref, duration = value
    else:
        raise ApiError(
            400,
            "bad_range",
            "extend must be {'recording': '<ref>', 'duration': '<duration>'}.",
        )
    if not isinstance(ref, str) or not ref.strip():
        raise ApiError(400, "bad_range", "extend.recording must be a non-empty string.")
    return ref, duration


def _parse_duration(value):
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "bad_range", f"Invalid duration {value!r}; use e.g. 30m or 1h30m.")
    cleaned = value.strip()
    pos = 0
    total_seconds = 0.0
    multipliers = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
    for match in _DURATION_TOKEN_RE.finditer(cleaned):
        if match.start() != pos:
            raise ApiError(400, "bad_range", f"Invalid duration {value!r}; use e.g. 30m or 1h30m.")
        amount = float(match.group(1))
        unit = match.group(2).lower()
        total_seconds += amount * multipliers[unit]
        pos = match.end()
    if pos != len(cleaned) or total_seconds <= 0.0:
        raise ApiError(400, "bad_range", f"Invalid duration {value!r}; use e.g. 30m or 1h30m.")
    return timedelta(seconds=total_seconds)


def _parse_moment(value, now):
    """Parse an ISO-8601 timestamp or local HH:MM[:SS] into a UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "bad_range", f"Invalid timestamp {value!r}.")
    cleaned = value.strip()
    local_match = _LOCAL_TIME_RE.match(cleaned)
    if local_match:
        hour = int(local_match.group(1))
        minute = int(local_match.group(2))
        second = int(local_match.group(3) or 0)
        local_now = now.astimezone()
        try:
            local_dt = local_now.replace(hour=hour, minute=minute, second=second, microsecond=0)
        except ValueError:
            raise ApiError(400, "bad_range", f"Invalid time {value!r}.") from None
        return local_dt.astimezone(UTC)
    try:
        if cleaned.endswith(("Z", "z")):
            return parse_utc(cleaned[:-1] + "Z")
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        raise ApiError(
            400, "bad_range", f"Invalid timestamp {value!r}; use ISO-8601 or HH:MM."
        ) from None
    if parsed.tzinfo is None:
        local_tz = now.astimezone().tzinfo
        return parsed.replace(tzinfo=local_tz).astimezone(UTC)
    return parsed.astimezone(UTC)
