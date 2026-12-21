"""Each recording lives in its own folder; delete, move and the start-up migration keep it whole."""

from datetime import datetime

import pytest

from audiorecorder.recordings.manager import (
    SLIDES,
    RecordingManager,
    new_recording_path,
    remove_empty_folder,
)
from audiorecorder.recordings.naming import folder_name, meeting_title

STARTED = datetime(2026, 11, 4, 10, 0, 0)
NAME = "20261104-100000-Weekly-sync"


def make_folder_recording(output, name=NAME, transcript=True, slides=True):
    folder = output / name
    folder.mkdir()
    audio = folder / f"{name}.m4a"
    audio.write_bytes(b"not really audio")
    if transcript:
        (folder / f"{name}.md").write_text("# Transcript", encoding="utf-8")
        (folder / f"{name}.summary.md").write_text("# Summary", encoding="utf-8")
    if slides:
        (folder / "0001 00-00-04.jpg").write_bytes(b"jpeg one")
        (folder / "slides.md").write_text("# Slides", encoding="utf-8")
    return audio


@pytest.mark.parametrize("raw,title", [
    ("Weekly sync | Microsoft Teams - Microsoft​ Edge", "Weekly sync"),
    ("(2) Budget review | Microsoft Teams", "Budget review"),
    ("Meet - Weekly sync - Google Chrome", "Weekly sync"),
    ("Meet - abc-defg-hij - Google Chrome", ""),
    ("Chat | Microsoft Teams - Google Chrome", ""),
    ("Active Microsoft Teams call", ""),
    ("Scheduled meeting", ""),
    ("Q1: plan/budget? <draft> | Microsoft Teams", "Q1 plan budget draft"),
    ("", ""),
])
def test_meeting_titles_become_folder_safe_names(raw, title):
    assert meeting_title(raw) == title


def test_a_long_title_is_cut_at_a_word_and_never_ends_with_a_dot():
    title = meeting_title("Word " * 20 + "| Microsoft Teams")
    assert len(title) <= 60 and title.endswith("Word")
    assert meeting_title("Sync with Radek... | Microsoft Teams") == "Sync with Radek"


def test_the_folder_name_is_the_start_time_and_the_title_when_known():
    assert folder_name(STARTED, "Weekly sync") == NAME
    assert folder_name(STARTED) == "20261104-100000"
    assert folder_name(STARTED, "Weekly sync (draft)") == "20261104-100000-Weekly-sync-draft"


def test_a_new_recording_gets_its_own_folder_and_a_free_name(tmp_path):
    first = new_recording_path(tmp_path, STARTED, "Weekly sync")
    second = new_recording_path(tmp_path, STARTED, "Weekly sync")
    assert first == str(tmp_path / NAME / f"{NAME}.m4a")
    assert second == str(tmp_path / f"{NAME}-2" / f"{NAME}-2.m4a")
    remove_empty_folder(second)
    assert sorted(p.name for p in tmp_path.iterdir()) == [NAME]


def test_scan_lists_folder_recordings_with_their_folder_and_slides(tmp_path):
    audio = make_folder_recording(tmp_path)
    (tmp_path / "loose.m4a").write_bytes(b"audio")
    (tmp_path / "other folder").mkdir()

    by_name = {r.name: r for r in RecordingManager(str(tmp_path)).scan()}

    assert set(by_name) == {NAME, "loose"}
    recording = by_name[NAME]
    assert recording.path == str(audio)
    assert recording.folder == str(tmp_path / NAME)
    assert recording.is_transcribed
    assert recording.outputs == (".md", ".summary.md", SLIDES)
    assert by_name["loose"].folder == ""


def test_move_takes_the_whole_folder(tmp_path):
    output, destination = tmp_path / "out", tmp_path / "archive"
    output.mkdir()
    destination.mkdir()
    audio = make_folder_recording(output)

    moved = RecordingManager(str(output)).move(str(audio), str(destination))

    assert moved == str(destination / NAME / f"{NAME}.m4a")
    assert not (output / NAME).exists()
    assert sorted(p.name for p in (destination / NAME).iterdir()) == [
        "0001 00-00-04.jpg", f"{NAME}.m4a", f"{NAME}.md", f"{NAME}.summary.md", "slides.md"]


def test_move_refuses_an_existing_folder_and_changes_nothing(tmp_path):
    output, destination = tmp_path / "out", tmp_path / "archive"
    output.mkdir()
    (destination / NAME).mkdir(parents=True)
    audio = make_folder_recording(output)

    with pytest.raises(FileExistsError):
        RecordingManager(str(output)).move(str(audio), str(destination))

    assert audio.exists() and (output / NAME / "slides.md").exists()
    assert list((destination / NAME).iterdir()) == []


def test_move_keeps_files_a_person_added_in_the_old_folder(tmp_path):
    output, destination = tmp_path / "out", tmp_path / "archive"
    output.mkdir()
    destination.mkdir()
    audio = make_folder_recording(output)
    (output / NAME / "notes.txt").write_text("mine", encoding="utf-8")

    RecordingManager(str(output)).move(str(audio), str(destination))

    assert sorted(p.name for p in (output / NAME).iterdir()) == ["notes.txt"]


def test_rename_renames_the_folder_with_the_files(tmp_path):
    audio = make_folder_recording(tmp_path)

    renamed = RecordingManager(str(tmp_path)).rename(str(audio), "Budget")

    assert renamed == str(tmp_path / "Budget" / "Budget.m4a")
    assert sorted(p.name for p in (tmp_path / "Budget").iterdir()) == [
        "0001 00-00-04.jpg", "Budget.m4a", "Budget.md", "Budget.summary.md", "slides.md"]
    assert not (tmp_path / NAME).exists()


def test_delete_removes_the_folder_with_everything_the_app_wrote(tmp_path):
    audio = make_folder_recording(tmp_path)
    RecordingManager(str(tmp_path)).delete(str(audio))
    assert list(tmp_path.iterdir()) == []


def test_delete_keeps_the_folder_when_a_person_added_a_file(tmp_path):
    audio = make_folder_recording(tmp_path)
    (tmp_path / NAME / "notes.txt").write_text("mine", encoding="utf-8")

    RecordingManager(str(tmp_path)).delete(str(audio))

    assert sorted(p.name for p in (tmp_path / NAME).iterdir()) == ["notes.txt"]


def test_migrate_moves_old_recordings_with_their_slides_into_folders(tmp_path):
    old = "Recording 2026-11-03 09-15-00 1a2b3c4d"
    (tmp_path / f"{old}.m4a").write_bytes(b"audio")
    (tmp_path / f"{old}.md").write_text("# Transcript", encoding="utf-8")
    slides = tmp_path / f"{old}.slides"
    slides.mkdir()
    (slides / "0001 00-00-04.jpg").write_bytes(b"jpeg")
    (slides / "index.md").write_text("# Slides", encoding="utf-8")
    (tmp_path / "Imported call.m4a").write_bytes(b"audio")
    (tmp_path / ".recording-staging.m4a").write_bytes(b"partial")

    assert RecordingManager(str(tmp_path)).migrate() == []

    new = "20261103-091500"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        ".recording-staging.m4a", "20261103-091500", "Imported-call"]
    assert sorted(p.name for p in (tmp_path / new).iterdir()) == [
        "0001 00-00-04.jpg", f"{new}.m4a", f"{new}.md", "slides.md"]
    assert (tmp_path / "Imported-call" / "Imported-call.m4a").exists()


def test_migrate_leaves_a_recording_in_use_where_it_is(tmp_path):
    from audiorecorder.transcription.jobs import TranscriptionJob

    audio = tmp_path / "Recording 2026-11-03 09-15-00 1a2b3c4d.m4a"
    audio.write_bytes(b"audio")
    with TranscriptionJob(audio).locked():
        failed = RecordingManager(str(tmp_path)).migrate()

    assert [path for path, _ in failed] == [str(audio)]
    assert audio.exists()
    assert not (tmp_path / "20261103-091500").exists()


def test_room_sidecar_marks_recording_and_follows_rename_and_move(tmp_path):
    output = tmp_path / "out"
    destination = tmp_path / "archive"
    output.mkdir()
    destination.mkdir()
    clip_name = "2026-12-21 10-00-00 - Room"
    audio = make_folder_recording(output, name=clip_name, transcript=False, slides=False)
    sidecar = audio.with_name(f"{clip_name}.room.json")
    sidecar.write_text('{"version": 1}\n', encoding="utf-8")

    manager = RecordingManager(str(output))
    scanned = manager.scan()
    assert len(scanned) == 1
    assert scanned[0].room is True

    renamed = manager.rename(str(audio), "Room discussion")
    assert (output / "Room discussion" / "Room discussion.room.json").is_file()

    moved = manager.move(renamed, str(destination))
    assert (destination / "Room discussion" / "Room discussion.room.json").is_file()
    assert RecordingManager(str(destination)).scan()[0].room is True
    assert moved.endswith("Room discussion.m4a")



@pytest.mark.parametrize("old,new", [
    ("2026-12-21 09-51-09 - Room", "20261221-095109-Room"),
    ("2026-12-21 09-51-09 - Room (earlier)", "20261221-095109-Room-earlier"),
    ("2026-11-04 10-00-00 - Weekly sync (2)", "20261104-100000-Weekly-sync-2"),
    ("2026-11-04 13-16-17", "20261104-131617"),
    ("Imported call", "Imported-call"),
    ("20261104-100000-Weekly-sync", "20261104-100000-Weekly-sync"),
])
def test_current_name_of_a_spaced_folder(old, new):
    from audiorecorder.recordings.naming import current_name

    assert current_name(old) == new


def test_migrate_renames_spaced_folders_with_all_their_files(tmp_path):
    old = "2026-11-04 10-00-00 - Weekly sync"
    make_folder_recording(tmp_path, name=old)
    (tmp_path / old / f"{old}.live.md").write_text("# Live", encoding="utf-8")
    (tmp_path / "notes").mkdir()

    assert RecordingManager(str(tmp_path)).migrate() == []

    assert sorted(p.name for p in tmp_path.iterdir()) == [NAME, "notes"]
    assert sorted(p.name for p in (tmp_path / NAME).iterdir()) == [
        "0001 00-00-04.jpg", f"{NAME}.live.md", f"{NAME}.m4a", f"{NAME}.md",
        f"{NAME}.summary.md", "slides.md"]
    assert RecordingManager(str(tmp_path)).migrate() == []


def test_migrate_points_linked_room_clips_at_the_renamed_source(tmp_path):
    import json

    source = "2026-12-21 10-00-00 - Room"
    earlier = "2026-12-21 09-50-00 - Room (earlier)"
    make_folder_recording(tmp_path, name=source, transcript=False, slides=False)
    make_folder_recording(tmp_path, name=earlier, transcript=False, slides=False)
    (tmp_path / earlier / f"{earlier}.room.json").write_text(json.dumps(
        {"version": 1, "linked_to": f"{source}/{source}.m4a", "relation": "earlier"}),
        encoding="utf-8")

    assert RecordingManager(str(tmp_path)).migrate() == []

    sidecar = tmp_path / "20261221-095000-Room-earlier" / "20261221-095000-Room-earlier.room.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    assert data["linked_to"] == "20261221-100000-Room/20261221-100000-Room.m4a"
    assert data["relation"] == "earlier"
