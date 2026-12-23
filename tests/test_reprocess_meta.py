from dataclasses import replace
from unittest.mock import MagicMock

import pytest
import yaml

from src import main
from src.booking_gate import CLIENT_EMAIL, BookingDecision
from src.config import EmployeeFolder
from src.preset_pipeline import PresetResult
from tests.test_main import (
    MATCHED_DECISION,
    _STT_NAME,
    _STT_STEM,
    _STT_TRANSCRIPT,
    _stt_config,
    make_config,
)

# What the first run knew and a manual command does not: Meet's attendees, the
# language of that transcription, the calendar guests, the matched booking.
OLD = {
    "language": "ru-RU",
    "stt_model": "deepgram/old-model",
    "participants": ["Angelica Munkueva", "Guest"],
    "client_emails": ["guest@example.com"],
    "planfix_task_id": "111",
    "planfix_task_url": "",
    "calendly_url": "https://calendly.example.com/e1",
}


def _previous(cfg, text=None):
    path = cfg.output_dir / f"{_STT_STEM}.meta.yml"
    path.write_text(text or yaml.safe_dump(OLD), encoding="utf-8")
    return path


def _config(tmp_path):
    return _stt_config(tmp_path, stt_language="multi")


def test_reprocessing_one_preset_keeps_what_only_the_first_run_knew(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    meta_path = _previous(cfg)
    txt = cfg.output_dir / f"{_STT_STEM}.txt"
    txt.write_text(_STT_TRANSCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        main.preset_pipeline, "run_presets",
        lambda *a, **k: {"keypoints": PresetResult("keypoints", text="## Задачи")},
    )
    item = {
        "file": {"id": "fid1", "name": _STT_NAME},
        "has_txt": True,
        "local_txt_path": txt,
    }

    main.process_item(MagicMock(), item, "folderA", cfg, reprocess_presets=["keypoints"])

    document = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    assert {key: document[key] for key in OLD} == OLD
    assert document["processed_at"]
    stt = (cfg.output_dir / f"{_STT_STEM}.stt").read_text(encoding="utf-8")
    assert "language: ru-RU" in stt and "- Guest" in stt


@pytest.mark.parametrize(
    ("previous", "fresh"),
    [
        (yaml.safe_dump(OLD), True),  # a new transcript brings its own values
        (None, False),  # nothing to keep
        ("participants: [unclosed", False),  # unreadable
        ("just a string", False),
    ],
)
def test_new_values_stand_without_a_usable_previous_document(previous, fresh, tmp_path):
    cfg = _config(tmp_path)
    if previous:
        _previous(cfg, previous)

    document = main._write_call_documents(
        MagicMock(), "fid1", _STT_NAME, "folderA", "folderA", _STT_TRANSCRIPT, {}, cfg,
        tmp_path, item={}, booking_decision=MATCHED_DECISION, fresh_transcript=fresh,
    )

    assert document["language"] == "multi"
    assert document["participants"] == [] and document["client_emails"] == []
    assert document["planfix_task_id"] == "851030"


def test_new_non_empty_values_win_over_the_previous_ones(tmp_path):
    cfg = _config(tmp_path)
    _previous(cfg)

    document = main._write_call_documents(
        MagicMock(), "fid1", _STT_NAME, "folderA", "folderA", _STT_TRANSCRIPT, {}, cfg,
        tmp_path, item={}, booking_decision=MATCHED_DECISION, participants=["Someone"],
        fresh_transcript=False,
    )

    assert "Someone" in document["participants"] and "Guest" not in document["participants"]
    assert document["planfix_task_id"] == "851030"
    assert document["language"] == "ru-RU"


def test_the_previous_document_is_read_from_drive_without_local_output(monkeypatch):
    cfg = make_config()
    monkeypatch.setattr(main.drive, "download_text", lambda service, file_id: yaml.safe_dump(OLD))

    assert main._previous_meta(MagicMock(), {"meta_yml_id": "m1"}, _STT_NAME, cfg) == OLD
    assert main._previous_meta(MagicMock(), {}, _STT_NAME, cfg) == {}


@pytest.mark.parametrize(
    ("decision", "marker", "linked"),
    [
        # Matched by email, nothing sent yet, and the lead is not found again.
        (BookingDecision(state="unmatched"), "", False),
        (BookingDecision(state="matched", task_id="111", reason=CLIENT_EMAIL), "", False),
        (BookingDecision(state="unmatched"), "111", True),
        (MATCHED_DECISION, "", True),
    ],
)
def test_telegram_links_only_what_this_run_knows(decision, marker, linked, monkeypatch):
    send = MagicMock(return_value=True)
    monkeypatch.setattr(main.notify, "send_message", send)
    monkeypatch.setattr(main.drive, "set_file_app_properties", MagicMock())
    config = make_config(folders=[EmployeeFolder("folderA", telegram=("-1",))])
    config = replace(config, planfix_presets=("keypoints",))
    document = {
        "planfix_task_id": "111",
        "planfix_task_url": "https://crm.example.com/task/111",
        "calendly_url": "https://calendly.example.com/e1",
    }
    item = {"file": {"id": "fid1", "name": _STT_NAME}, "planfix_comment_task_id": marker}

    main._send_telegram_summary(
        MagicMock(), item, "fid1", "folderA", config, {"keypoints": "tasks"},
        decision, meta_document=document,
    )

    text = send.call_args.args[0]
    assert ("crm.example.com" in text, "calendly.example.com" in text) == (linked, linked)
    assert document["planfix_task_id"] == "111"
