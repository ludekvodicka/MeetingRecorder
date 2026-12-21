# Session end, recovery and one copy per user

## Decision

A recording must survive a Windows sign-out or a crash, and a second Windows user on the same
machine must be able to run the application. Closing the window during a recording asks first.

## Behavior

- **Sign-out during a recording or room buffer.** `QApplication.commitDataRequest` (Windows
  `WM_QUERYENDSESSION`) calls `MainWindow.end_session`. It stops the call capture and shuts
  down the room buffer child process concurrently inside the `SESSION_END_STOP_SECONDS` (4 s)
  window, so both WAV files and the active Ogg/Opus segment are closed before Windows can kill
  the process. Encoding may not finish in time.
- **Recovery at start-up.** `RecordingManager.orphaned_captures` finds `_rec_mic_<id>.wav`
  files, with their `_rec_system_<id>.wav` partner and `_rec_slides_<id>/` folder when they
  exist, in the output directory.
  The encoder deletes both WAVs after a successful encode, so any left at start-up belong to a
  session that ended or crashed mid-recording. `MainWindow._recover_orphaned_captures` encodes
  each pair into a new recording folder named after the creation time of the microphone WAV,
  the start of the recording ([recording folders](recording-folders.md)). libsndfile reads the audio even
  when the process died before it wrote the final WAV header.
- **A capture that cannot be encoded** is renamed `Unrecovered_mic_<id>.wav` /
  `Unrecovered_system_<id>.wav`, so start-up does not retry it, and the user is told where it is.
- **Close during a recording or room buffer.** A close the user starts asks before stopping an
  active call recording, the room buffer, or Windows sign-in start (combined into one question
  when both a recording and the buffer are active). Tray Quit asks when the room buffer or
  sign-in start is active. A quit already in progress, `/v1/app/quit` (`quit_without_prompt`),
  self-update restart and a session end do not ask, because nobody is there to answer.
- **One copy per user.** A `QLockFile` in the user's temporary directory arbitrates. The local
  socket that lets a second start bring the window forward is named per user
  (`user_server_name`, a hash of the home directory), because Windows named pipes are
  machine-wide. A copy of an older build listens on `LEGACY_SERVER_NAME`; a new start checks
  that name too, so two builds do not install two keyboard hooks. If the socket cannot listen,
  the copy still runs: the lock already keeps a second copy out.

## Entry points

- `audiorecorder/app.py`: `end_session` on `commitDataRequest`, `SingleInstance` setup.
- `audiorecorder/ui/main_window.py`: `end_session`, `_recover_orphaned_captures`, `closeEvent`.
- `audiorecorder/recordings/manager.py`: `orphaned_captures`, `set_aside_capture`.
- `audiorecorder/audio/session.py`: `CaptureSession.wait_idle`.
- `audiorecorder/single_instance.py`: `SingleInstance`, `user_server_name`.

## Constraints and trade-offs

- Recovery scans only the current output directory. Capture files left in a previous output
  directory stay where they are.
- A cancelled sign-out leaves the recording stopped and saved; the window does not ask again
  on close in that run, because the session-end flag stays set.
- Live subtitles, speaker lines and the meeting subject are kept in `_rec_live_<id>.json`
  beside the WAVs (`recordings/journal.py`). `_watch_call` rewrites it every 5 seconds while
  recording when it changed, `_capture_stopped` writes the final state, and it is removed after
  the sidecars are written. Recovery names the folder with the subject and writes `.live.md`
  and the speaker files from it; a capture that cannot be encoded keeps it as
  `Unrecovered_live_<id>.json`. At most the last 5 seconds of live lines can be lost. The WAVs
  themselves are written continuously and deleted only after the M4A is published, so a crash
  during encoding keeps all audio. Slide snapshots are recovered: `orphaned_captures` pairs `_rec_slides_<id>/` with the WAVs of the same id, and
  the snapshots move into the recording's folder after the recovered M4A is published. A capture
  that cannot be encoded keeps its `_rec_slides_<id>/` beside the `Unrecovered_*` WAVs. See
  [slide snapshots](slide-snapshots.md).
- Tests: `tests/test_session_recovery.py`, `tests/test_live_journal.py`,
  `tests/test_single_instance.py`.
