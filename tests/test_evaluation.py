from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import MagicMock

import pytest
import yaml

from src import cli, evaluation, main, preset_pipeline
from src.config import NameRule, load_config
from src.openai_pipeline import OpenAIPipeline
from src.preset_pipeline import PresetResult
from src.presets import Preset
from tests.test_main import MATCHED_DECISION, _item, gate_item, make_config

CRITERIA = (
    evaluation.Criterion("talk", "Разговор", 2),
    evaluation.Criterion("close", "Закрытие", 3),
)
ANSWER = """```yaml
scored: true
scores: {talk: 2, close: 1}
```

## Разговор (2 / 2)
**Цитата:** «выдуманная реплика» (00:01:00)

## Главный совет
Назовите срок.
"""
NOT_SCORED = '```yaml\nscored: false\nreason: "внутренняя встреча"\n```\nНе оценивается.'
NAME = "rec.mp4"


def _config(tmp_path, **over):
    presets = (
        Preset(name="keypoints", instructions="k"),
        Preset(name="evaluation", instructions="e", optional=True),
    )
    config = make_config(
        output_target="folder", output_dir=tmp_path, output_also_drive=True,
        presets=presets,
    )
    return replace(config, evaluation_criteria=CRITERIA, **over)


def test_parse_scores():
    assert evaluation.parse_scores(ANSWER, CRITERIA) == {"talk": 2, "close": 1}
    assert evaluation.parse_scores(NOT_SCORED, CRITERIA) is None
    # Without the fence, as the model often answers.
    bare = ANSWER.replace("```yaml\n", "").replace("```\n", "")
    assert evaluation.parse_scores(bare, CRITERIA) == {"talk": 2, "close": 1}


@pytest.mark.parametrize(
    "scores",
    ["{talk: 2}", "{talk: 2, close: 4}", "{talk: 2, close: 1.0}", "{talk: true, close: 1}",
     "{talk: 2, close: '1'}", "{talk: 2, close: 1, extra: 0}", "{talk: -1, close: 1}"],
)
def test_malformed_scores_leave_the_call_unscored(scores, caplog):
    text = f"```yaml\nscores: {scores}\n```\n"
    assert evaluation.scores_or_none(text, CRITERIA, "v1") is None
    assert "unscored [file_id=v1]" in caplog.text
    assert evaluation.scores_or_none("no block", CRITERIA, "v1") is None


def test_comment_section_has_totals_and_advice_but_no_quotes():
    section = evaluation.comment_section(ANSWER, CRITERIA, "v1")
    assert "3 из 5" in section and "- Закрытие: 1/3" in section
    assert "Назовите срок." in section and "реплика" not in section
    assert evaluation.comment_section(NOT_SCORED, CRITERIA, "v1") == ""


def test_optional_preset_alone_does_not_make_an_old_record_pending(tmp_path):
    config = _config(tmp_path)
    item = _item(name=NAME, has_txt=True)
    item["local_txt_path"] = tmp_path / "rec.txt"
    item["local_artifact_paths"] = {"keypoints": tmp_path / "rec.keypoints.md"}
    assert not main._needs_preset_reprocess(item, config, needs_txt=False)
    item["local_artifact_paths"] = {}
    assert main._needs_preset_reprocess(item, config, needs_txt=False)
    assert main._missing_preset_names(item, config) == ["keypoints", "evaluation"]


def _run_stage(config, tmp_path, monkeypatch, evaluation_result):
    results = {"keypoints": PresetResult("keypoints", text="тезисы"),
               "evaluation": evaluation_result}
    monkeypatch.setattr(main.preset_pipeline, "run_presets", lambda *a, **k: results)
    unproduced: set[str] = set()
    produced = main._run_preset_stage(
        MagicMock(), "v1", NAME, "transcript", "folderA", "c1", tmp_path, config,
        speaker_names=None, artifact_ids={}, reprocess=False, usage={},
        unproduced=unproduced,
    )
    return produced, unproduced


@pytest.mark.parametrize(
    "result",
    [PresetResult("evaluation", error="TimeoutError"), PresetResult("evaluation")],
)
def test_optional_failure_or_blank_answer_holds_nothing_back(
    result, tmp_path, monkeypatch, caplog
):
    produced, unproduced = _run_stage(_config(tmp_path), tmp_path, monkeypatch, result)
    assert produced == {"keypoints": "тезисы"} and not unproduced
    if result.error:
        assert "[file_id=v1]: TimeoutError" in caplog.text and NAME not in caplog.text


def test_evaluation_stays_local_with_also_drive(tmp_path, monkeypatch):
    drive_write = MagicMock()
    monkeypatch.setattr(main.output, "_write_to_drive", drive_write)
    config = _config(tmp_path)
    _run_stage(config, tmp_path, monkeypatch, PresetResult("evaluation", text=ANSWER))
    assert (tmp_path / "rec.evaluation.md").read_text(encoding="utf-8") == ANSWER
    drive_write.assert_not_called()
    payload = main._webhook_payload(
        "v1", NAME, "folderA", config, "t", {"keypoints": "k", "evaluation": ANSWER}
    )
    assert list(payload["artifacts"]) == ["keypoints"]


@pytest.mark.parametrize("enabled", [False, True])
def test_scores_reach_the_comment_only_when_switched_on_and_never_telegram(
    enabled, tmp_path, monkeypatch
):
    send = MagicMock(return_value=True)
    monkeypatch.setattr(main.planfix, "send_comment", send)
    monkeypatch.setattr(main.drive, "set_file_app_properties", MagicMock())
    config = _config(
        tmp_path, evaluation_planfix_comment=enabled,
        planfix_create_comment_url="https://crm.example.com/c",
        planfix_presets=("keypoints",),
    )
    artifacts = {"keypoints": "Задачи: раз", "evaluation": ANSWER}
    main._send_planfix_comment(
        MagicMock(), gate_item("v1"), "v1", config, artifacts, MATCHED_DECISION
    )
    assert ("3 из 5" in send.call_args.kwargs["description"]) is enabled
    telegram = [
        main._telegram_summary(
            main._summary_artifacts(a, config, NAME), config.planfix_presets
        )
        for a in (artifacts, {"keypoints": "Задачи: раз"})
    ]
    assert telegram[0] == telegram[1] != ""


@pytest.mark.parametrize(
    "raw",
    [{"planfix": {"presets": ["keypoints", "evaluation"]}},
     {"output": {"stt_presets": ["evaluation"]}},
     {"output": {"target": "drive"}},
     {"presets": {"keypoints": {"depends_on": ["evaluation"]}}},
     {"evaluation": {"criteria": []}}],
)
def test_config_refuses_setups_that_would_leak_or_block(raw, tmp_path):
    data = {
        "folders": [{"folder_id": "f1"}],
        "output": {"target": "folder", "dir": "results"},
        "presets": {"evaluation": {"instructions": "e", "optional": True}},
        "evaluation": {"criteria": [{"key": "talk", "max": 2}]},
    }
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert load_config(config_path=path, validate_providers=False).evaluation_planfix_comment is False
    for section, values in raw.items():
        data.setdefault(section, {}).update(values)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError, match="evaluation|optional"):
        load_config(config_path=path, validate_providers=False)


def test_summary_counts_calls_and_keeps_a_renamed_manager_once(tmp_path, monkeypatch, capsys):
    def meta(stem, manager="Old Name", task="", tags=(), day="2026-12-17", video=None):
        document = {
            "video_id": video or stem, "manager": manager, "manager_email": "m@example.com",
            "planfix_task_id": task, "tags": list(tags), "date": f"{day}T10:00:00",
            "client": "Client Person", "client_emails": ["c@example.com"],
        }
        (tmp_path / f"{stem}.meta.yml").write_text(yaml.safe_dump(document), encoding="utf-8")

    meta("a", task="111")
    meta("a-renamed", task="111", video="a")
    meta("b", manager="New Name", task="999")
    meta("c", tags=["internal"])
    meta("d", day="2026-11-01")
    (tmp_path / "a.evaluation.md").write_text(ANSWER, encoding="utf-8")
    config = _config(
        tmp_path, planfix_lead_by_email_skip_tags=("internal",),
        call_booking_name_rules=(NameRule(pattern=None, task_id="999"),),
    )
    config = replace(
        config, folders=(replace(config.folders[0], email="M@example.com", name="New Name"),)
    )
    monkeypatch.setattr(cli, "load_config", lambda **_: config)
    out = tmp_path / "report.md"

    cli.main(["summary", "--since", "2026-12-16", "--until", "2026-12-22", "--output", str(out)])

    report = out.read_text(encoding="utf-8")
    assert "Созвонов всего: 3" in report and "Внутренних: 1" in report
    assert "С клиентом: 2" in report and "Дошло до лида: 1 (50%)" in report
    assert "| New Name | 3 | 2 | 1 | 1 | 3.0 |" in report
    assert "| Закрытие (3) | 1.0 |" in report and "(n=1)" in report
    assert "Client Person" not in report and "example.com" not in report


@pytest.mark.parametrize(
    ("older", "newer", "row"),
    [
        # The latest processing wins over the file name order.
        ({"tags": ["internal"]}, {"tags": []}, (1, 0)),
        # Tags written as one string are still tags.
        ({}, {"tags": "other, internal"}, (1, 1)),
        # An impossible or missing date skips the call instead of crashing.
        ({"date": "2026-99-99"}, {"date": "2026-99-99"}, (0, 0)),
        ({"date": ""}, {"date": ""}, (0, 0)),
    ],
)
def test_summary_survives_odd_meta_files(older, newer, row, tmp_path, caplog):
    base = {"video_id": "v1", "date": "2026-12-17", "source_name": "Client Person.mp4"}
    for stem, extra, processed in (("b-old", older, "2026-12-17"), ("a-new", newer, "2026-12-18")):
        document = {**base, **extra, "processed_at": processed}
        if not document["date"] or "99" in document["date"]:
            document["source_name"] = f"Client Person {document['date']}.mp4"
        (tmp_path / f"{stem}.meta.yml").write_text(yaml.safe_dump(document), encoding="utf-8")

    report = evaluation.summary(
        tmp_path, date(2026, 12, 16), date(2026, 12, 22), criteria=CRITERIA,
        suffix=".evaluation.md", internal_tags=("internal",), non_lead_tasks=set(),
        folder_names={},
    )

    assert f"Созвонов всего: {row[0]}" in report and f"Внутренних: {row[1]}" in report
    assert "Client Person" not in caplog.text
    if not row[0]:
        assert "no date [file_id=v1]" in caplog.text


@pytest.mark.parametrize("today", [date(2027, 1, 4), date(2027, 1, 10)])
def test_last_week_is_monday_to_sunday_across_the_year_boundary(today):
    assert cli.last_week(today) == (date(2026, 12, 28), date(2027, 1, 3))


@pytest.mark.parametrize(
    ("chat", "delivered", "error"),
    [("42", True, None), ("42", False, "send failed"), ("-10042", True, "private chat"),
     ("@team", True, "private chat"), ("", True, "private chat")],
)
def test_summary_goes_to_a_private_telegram_chat_only(chat, delivered, error, tmp_path, monkeypatch):
    config = replace(_config(tmp_path), telegram_bot_token="t", telegram_chat_id=chat)
    monkeypatch.setattr(cli, "load_config", lambda **_: config)
    send = MagicMock(return_value=delivered)
    monkeypatch.setattr(cli.notify, "send_message", send)
    argv = ["summary", "--last-week", "--telegram", "--output", str(tmp_path / "report.md")]

    if error:
        with pytest.raises(SystemExit, match=error):
            cli.main(argv)
    else:
        cli.main(argv)

    if error == "private chat":
        send.assert_not_called()
        return
    since, until = cli.last_week(datetime.now(timezone.utc).date())
    text = send.call_args.args[0]
    assert text.startswith(
        f"Сводка созвонов {since} - {until}. Баллы не сверены с оценками Андрея, "
        "сравнивать по ним менеджеров рано.\n\n- Созвонов всего: 0"
    )
    assert send.call_args.kwargs["chat_id"] == "42"


def test_summary_sends_an_explicit_period_to_telegram(tmp_path, monkeypatch):
    config = replace(_config(tmp_path), telegram_bot_token="t", telegram_chat_id="42")
    monkeypatch.setattr(cli, "load_config", lambda **_: config)
    send = MagicMock(return_value=True)
    monkeypatch.setattr(cli.notify, "send_message", send)

    cli.main(["summary", "--since", "2026-12-16", "--until", "2026-12-22", "--telegram",
              "--output", str(tmp_path / "report.md")])

    assert send.call_args.args[0].startswith("Сводка созвонов 2026-12-16 - 2026-12-22. ")


@pytest.mark.parametrize("argv", [[], ["--since", "2026-12-16"], ["--last-week", "--until", "2026-12-22"]])
def test_summary_needs_one_complete_period(argv, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda **_: _config(tmp_path))
    with pytest.raises(SystemExit, match="--last-week"):
        cli.main(["summary", *argv])


def test_optional_preset_runs_with_a_short_leash(monkeypatch):
    built = {}

    class Fake:
        def __init__(self, **kwargs):
            built[kwargs.get("max_retries")] = kwargs

        def run(self, instructions, input_text):
            return "ok", {}

        def close(self):
            pass

    monkeypatch.setattr(preset_pipeline, "OpenAIPipeline", Fake)
    presets = (
        Preset(name="keypoints", instructions="k", batch=False),
        Preset(name="evaluation", instructions="e", optional=True),
    )
    config = replace(make_config(presets=presets), openai_batch=True, openai_batch_wait=False)
    preset_pipeline.run_presets("text", NAME, config, config.presets)

    assert built[0]["timeout"] == 120 and built[0]["use_batch"] is False
    assert "timeout" not in built[None]

    client = MagicMock()
    monkeypatch.setattr("openai.OpenAI", client)
    OpenAIPipeline(api_key="sk", timeout=120, max_retries=0)._get_client()
    client.assert_called_once_with(api_key="sk", timeout=120, max_retries=0)
