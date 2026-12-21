# Room buffer

## Decision

Meeting Recorder offers an optional, Windows-only always-on room microphone buffer. While
enabled, a dedicated child process records the selected microphone nonstop into local Ogg/Opus
segments kept for a rolling retention window (default 2 hours). When a conversation turns out
to matter, the user or an AI agent cuts a time range out of the buffer into an ordinary library
recording and optionally transcribes it with Soniox.

Key architectural choices:

- **Separate child process (`--room-buffer`).** PortAudio enumerates devices once per process;
  keeping a long-lived `PyAudio` instance inside the GUI process would freeze the device list
  for `WasapiBackend`, Test Audio and Settings. Running capture in a child process of the same
  executable gives each restart a fresh PortAudio device list, isolates audio faults, and ends
  with the application so the executable is never locked during self-update.
- **Local app data storage.** Segments live under
  `Path(platformdirs.user_data_dir("AudioRecorder", appauthor=False)) / "room-buffer"` (never
  under the library output folder) so cloud-synced output folders do not upload continuous room
  audio. An environment variable (`MEETING_RECORDER_BUFFER_DIR`) overrides the folder in tests.
- **UTC-named Ogg/Opus segments with `.levels`.** Each segment is mono 48 kHz Opus at the
  configured bitrate (16, 24 or 32 kbit/s, default 24 kbit/s), rolled at 5 minutes, named by
  its UTC start (`room-YYYYMMDDTHHMMSSZ.ogg`) so DST transitions and local clock changes cannot
  collide. Ogg/Opus remains decodable up to the last complete page after a crash. A sibling
  `.levels` file stores one signed-int8 dBFS byte per 100 ms (`[-128, 0]`), giving O(1)
  duration reads without opening hundreds of Ogg containers on the Qt main thread.
- **Stdio control and gap recording.** The worker prints JSON-line events on stdout (`started`,
  `segment`, `gap`, `level`, `error`) and reads commands on stdin (`stop`, `roll`). Closing
  stdin signals parent exit and the worker closes its segment within 2 seconds. On Windows, the
  supervisor also binds the child to a Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)
  so one-file PyInstaller grandchildren terminate cleanly. Both audio-vs-monotonic drift (> 2 s)
  and wall-vs-monotonic divergence (> 2 s) roll the segment and record a `sleep` gap; 10 s of
  no frames exits `EXIT_STALLED` (5); missing device exits `EXIT_DEVICE_MISSING` (3); stream
  failure exits `EXIT_STREAM_FAILED` (4); disk full (`ENOSPC`) exits `EXIT_WRITE_FAILED` (6)
  and halts without a retry loop until resumed. Other failures retry after 5 seconds.
- **Persistent pause and independent retention.** Pausing stops the child (closing the
  microphone), persists `room_buffer_paused_until` (UTC ISO) in `config.json`, and schedules a
  timer to resume automatically when the pause ends. Retention runs at startup and every hour
  regardless of whether the buffer is enabled, skipping any segment pinned by `hold()` during a
  clip job. `delete_all()` stops the worker before unlinking files so Windows file handles do
  not block deletion.
- **Conversation-snapped clips with sidecars.** Resolving `--last` or `--extend` snaps the
  start to the end of the nearest silence (or gap) of at least `room_buffer_silence_minutes`
  (default 3) within half the requested duration, clamped to the oldest segment. Trailing
  silence is trimmed for `--last` and `--after`; `--from`/`--to` stay exact and `--extend`
  keeps its end anchored to the referenced clip's start. Covered segments are decoded at exact
  sample counts, joined with 1 second of silence per gap, encoded to 64 kbit/s mono AAC via
  `encode_blocks_to_m4a`, and published through `new_recording_path` as `<start> - Room` with a
  versioned room sidecar (`<name>.room.json`) holding requested/actual ranges, snap offset,
  gaps, clip offset map, microphone name and optional link fields.
- **Serial clip queue and single transcription trigger.** `ClipQueue` cuts one job at a time on
  a worker thread (`queued`, `cutting`, `transcribing`, `done`, `no_speech`, `failed`), calling
  `RoomBufferService.roll()` before reading ranges touching "now". A cut job stays `cutting`
  until the main thread takes the new recording into the library; only then does it move on,
  so a client that reads `done` finds the recording and the queue idle. Clips never pass through
  `_transcribe_when_saved`: API clips transcribe only when `transcribe: true`; status-bar and
  tray saves follow `auto_transcribe`. Ranges exceeding `room_buffer_max_transcribe_minutes`
  (default 180) with `transcribe: true` are refused as `too_long` unless `allow_long: true`.
  Ranges with no detected speech are saved as `no_speech` and never sent to Soniox.
- **Linked follow-up clips (`--extend` / `--after`).** Extending an existing clip before its
  start or continuing after its end creates a separate linked recording (`<start>-Room-earlier`
  or `<start>-Room-later`) whose room sidecar records `linked_to` and `relation`, so only the new audio
  is transcribed.
- **Windows sign-in start, tray and quit prompt.** Enabling sign-in start writes the Windows
  registry Run value `VALUE` (`"MeetingRecorder"`) under the per-user Run key (`RUN_KEY`)
  with the launch command plus `--background` (refreshed at each startup while enabled).
  `--background` starts hidden in the tray; if the taskbar tray is not yet ready at sign-in,
  `MainWindow` retries for 30 s before falling back to showing the window. The tray icon stays
  active whenever `minimize_to_tray`, `room_buffer_enabled` or `windows_login.is_enabled()` is
  true. While the buffer or sign-in start is on, the window close button and tray Quit confirm
  before stopping the buffer (combined with the active-recording prompt when both apply),
  whereas OS sign-out (`end_session`) and `/v1/app/quit` (`quit_without_prompt`) never prompt.
- **Config versioning.** `config.py` introduces `CONFIG_VERSION = 1` and `migrate()`, adding
  defaults to unversioned files and raising `ConfigVersionError(ValueError)` on unknown future
  versions so `load_config` preserves the file as a backup. The buffer microphone defaults to
  `None` (Windows default input).

## Process and module structure

```dot
digraph "room-buffer-architecture" {
  rankdir=LR;
  nodesep=0.3;
  ranksep=0.5;
  node [shape=box, style="rounded,filled", fontname="Segoe UI", fontsize=11, penwidth=1.2];
  edge [color="#8b949e", fontname="Consolas", fontsize=9, arrowsize=0.7];
  subgraph "cluster_app" {
    label="PROCESS: MEETINGRECORDER";
    style=dashed;
    color="#8b949e";
    fontsize=10;
    "api" [label="RemoteControl\napi /v1/buffer/*", fillcolor="#fbbf2426", color="#fbbf24"];
    "window" [label="MainWindow\nstatus bar, tray, close", fillcolor="#fbbf2426", color="#fbbf24"];
    "service" [label="RoomBufferService\nsupervises child", fillcolor="#3fb95026", color="#3fb950"];
    "clips" [label="ClipQueue\nroombuffer clip jobs", fillcolor="#3fb95026", color="#3fb950"];
    "capture" [label="CaptureSession\ncall capture", fillcolor="#8b949e14", color="#8b949e"];
    "login" [label="windows_login\nHKCU Run adapter", fillcolor="#3fb95026", color="#3fb950"];
  }
  subgraph "cluster_child" {
    label="PROCESS: --room-buffer";
    style=dashed;
    color="#3fb950";
    fontsize=10;
    "worker" [label="roombuffer.worker\nPyAudio + Opus writer", fillcolor="#3fb95026", color="#3fb950"];
  }
  "mrctl" [label="mrctl.py\nagent CLI", fillcolor="#fbbf2426", color="#fbbf24"];
  "segments" [label="room-buffer/\nOgg + .levels + events.jsonl", shape=cylinder, fillcolor="#3fb95026", color="#3fb950"];
  "library" [label="Library folder\nM4A + .room.json", shape=cylinder, fillcolor="#fbbf2426", color="#fbbf24"];
  "run" [label="HKCU Run\nsign-in entry", shape=note, fillcolor="#3fb95026", color="#3fb950"];
  "mrctl" -> "api" [label="REST /v1/buffer", color="#3fb950", fontcolor="#3fb950"];
  "api" -> "clips" [label="submit", color="#3fb950", fontcolor="#3fb950"];
  "window" -> "service" [label="apply / pause / shutdown", color="#3fb950", fontcolor="#3fb950"];
  "service" -> "worker" [label="spawn / stdio", color="#3fb950", fontcolor="#3fb950"];
  "worker" -> "segments" [label="write", color="#3fb950", fontcolor="#3fb950"];
  "clips" -> "segments" [label="read", color="#3fb950", fontcolor="#3fb950"];
  "clips" -> "library" [label="publish", color="#3fb950", fontcolor="#3fb950"];
  "login" -> "run" [label="winreg", color="#3fb950", fontcolor="#3fb950"];
  "capture" -> "library" [label="publish"];
}
```

## Entry points

| File | Role |
|---|---|
| `audiorecorder/__main__.py` | Dispatches `--room-buffer` before importing PyQt6 |
| `audiorecorder/roombuffer/protocol.py` | Worker flag, exit codes (0/3/4/5/6), stdio commands and UTC helpers |
| `audiorecorder/roombuffer/storage.py` | Buffer folder resolution, UTC naming, O(1) `.levels` duration, retention and `events.jsonl` |
| `audiorecorder/roombuffer/segments.py` | `SegmentWriter` encoding 48 kHz mono Ogg/Opus and 100 ms `.levels` |
| `audiorecorder/roombuffer/worker.py` | Child capture loop, WASAPI non-loopback input lookup, resampling, drift/stall/disk-full handling |
| `audiorecorder/roombuffer/service.py` | `RoomBufferService` supervision, Win32 Job Object, retry, pause timer, retention and `roll()` |
| `audiorecorder/roombuffer/timeline.py` | Speech activity detection, event-joined gaps, UTC range resolution and start snapping |
| `audiorecorder/roombuffer/clips.py` | `ClipQueue`, room sidecars (`<name>.room.json`), segment joiner and single-trigger transcription handoff |
| `audiorecorder/audio/encoder.py` | `encode_blocks_to_m4a` non-deleting mono AAC publication |
| `audiorecorder/windows_login.py` | Windows per-user Run sign-in start adapter with `--background` |
| `audiorecorder/ui/room_buffer_status.py` | Blue `accent` status-bar pill, save/pause/resume menu and tray helpers |
| `audiorecorder/ui/settings_dialog.py` | Windows-only `Room buffer` tab and General sign-in checkbox |
| `audiorecorder/ui/main_window.py` | Service/queue wiring, tray lifecycle, quit prompt and `quit_without_prompt` |
| `audiorecorder/api/commands.py` | `/v1/buffer/*` routes on `RemoteControl` |
| `skills/meeting-recorder/mrctl.py`, `SKILL.md` | `mrctl.py buffer` subcommands and agent guidance |

## Constraints and trade-offs

- **Windows only.** On macOS and Linux the `Room buffer` tab and status-bar item are hidden,
  `RoomBufferService` reports `unsupported`, and `/v1/buffer/*` answers `409 buffer_unsupported`.
- **Shared-mode microphone capture.** An application opening the microphone in exclusive mode
  blocks the worker; the service reports `failed` and retries every 5 seconds.
- **Call-start detection unaffected.** `audiorecorder/meetings/microphone_use.py` matches only
  known meeting applications and browsers, so the buffer worker never triggers automatic call
  recording.
- **No API device or enable switches.** The local API can read status/activity, cut/transcribe
  clips, and pause/resume, but cannot enable the buffer or change its microphone.
- **Privacy and consent.** Continuous room recording is opt-in, visibly indicated by the blue
  status-bar item and tray menu, and closes the microphone while paused. Audio stays on disk
  locally unless a clip is explicitly sent to Soniox.
- **Speech threshold.** Activity detection uses the queried window's 10th-percentile level plus
  12 dB clamped to `[-55, -30]` dBFS with a 2-second speech merge; this avoids raising the floor
  during continuous speech while handling quiet digital-zero microphones.
