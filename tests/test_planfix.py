import logging
from unittest.mock import MagicMock

import pytest
import requests

from src import planfix
from src.planfix import send_comment

URL = "https://bot.example.com/agent/leads/tool/planfix_create_comment"


def _post_mock(monkeypatch, *, raises=None):
    response = MagicMock()
    if raises is None:
        response.raise_for_status = MagicMock()
        post = MagicMock(return_value=response)
    else:
        post = MagicMock(side_effect=raises)
    monkeypatch.setattr(planfix.requests, "post", post)
    return post


def test_posts_task_id_and_description(monkeypatch):
    post = _post_mock(monkeypatch)

    sent = send_comment(url=URL, task_id="861300", description="## keypoints\nтезис")

    assert sent is True
    post.assert_called_once()
    args, kwargs = post.call_args
    assert args[0] == URL
    assert kwargs["json"] == {"taskId": 861300, "description": "## keypoints\nтезис"}
    assert kwargs["timeout"] == 10


def test_sends_bearer_token(monkeypatch):
    post = _post_mock(monkeypatch)

    send_comment(url=URL, token="planfix-secret", task_id="1", description="x")

    _, kwargs = post.call_args
    assert kwargs["headers"] == {"Authorization": "Bearer planfix-secret"}


def test_blank_url_is_a_no_op(monkeypatch):
    post = _post_mock(monkeypatch)

    assert send_comment(url="   ", task_id="1", description="x") is False
    post.assert_not_called()


def test_blank_description_is_a_no_op(monkeypatch):
    post = _post_mock(monkeypatch)

    assert send_comment(url=URL, task_id="1", description="  ") is False
    post.assert_not_called()


def test_non_numeric_task_id_is_refused(monkeypatch):
    post = _post_mock(monkeypatch)

    assert send_comment(url=URL, task_id="not-a-number", description="x") is False
    post.assert_not_called()


def test_failure_returns_false_and_leaks_nothing(monkeypatch, caplog):
    _post_mock(monkeypatch, raises=requests.ConnectionError("connect to secret-host"))

    with caplog.at_level(logging.WARNING):
        sent = send_comment(
            url=URL,
            token="planfix-secret",
            task_id="861300",
            description="конфиденциальные тезисы встречи",
        )

    assert sent is False
    logged = caplog.text
    assert "ConnectionError" in logged
    assert "planfix-secret" not in logged
    assert "конфиденциальные" not in logged


def test_proxy_is_used_when_set(monkeypatch):
    post = _post_mock(monkeypatch)

    send_comment(url=URL, proxy_url="http://proxy:3128", task_id="1", description="x")

    _, kwargs = post.call_args
    assert kwargs["proxies"] == {"http": "http://proxy:3128", "https": "http://proxy:3128"}


# --- lead search by the client's email ---------------------------------------------

SEARCH_URL = "https://bot.example.com/agent/leads/tool/planfix_search_lead_task"
ONE_LEAD = {"taskId": 900001, "totalTasks": 1, "found": True}
NO_LEAD = {"taskId": 0, "totalTasks": 0, "found": False}


def _search(monkeypatch, *answers):
    responses = [
        answer if isinstance(answer, Exception) else MagicMock(json=MagicMock(return_value=answer))
        for answer in answers
    ]
    post = MagicMock(side_effect=responses)
    monkeypatch.setattr(planfix.requests, "post", post)
    emails = [f"client{i}@example.com" for i in range(len(answers))]
    result = planfix.find_lead_task(comment_url=URL, token="planfix-secret", emails=emails)
    return result, post


def test_find_lead_asks_the_search_tool_beside_the_comment_tool(monkeypatch):
    result, post = _search(monkeypatch, ONE_LEAD)

    assert result == ("900001", "")
    args, kwargs = post.call_args
    assert args[0] == SEARCH_URL
    assert kwargs["json"] == {"email": "client0@example.com"}
    assert kwargs["headers"] == {"Authorization": "Bearer planfix-secret"}
    assert kwargs["timeout"] > 10


@pytest.mark.parametrize(
    "answers",
    [
        (NO_LEAD,),
        ({"taskId": 900001, "totalTasks": 2, "found": True},),
        ({**ONE_LEAD, "error": "boom"},),
        ({**NO_LEAD, "taskSearchError": "boom"},),
        (requests.Timeout("client0@example.com"),),
        (ONE_LEAD, {**ONE_LEAD, "taskId": 900002}),
        (ONE_LEAD, requests.Timeout()),
        ({**ONE_LEAD, "found": "false"},),
        ({**ONE_LEAD, "totalTasks": 1.9},),
        ({**ONE_LEAD, "taskId": True},),
        ({**ONE_LEAD, "taskId": 0},),
        (["not", "an", "object"],),
    ],
)
def test_find_lead_gives_up_on_anything_but_exactly_one(monkeypatch, answers):
    (task_id, why), _ = _search(monkeypatch, *answers)

    assert task_id == ""
    assert why and "example.com" not in why


def test_find_lead_accepts_one_lead_agreed_by_every_address_that_has_one(monkeypatch):
    result, _ = _search(monkeypatch, NO_LEAD, ONE_LEAD, ONE_LEAD)

    assert result == ("900001", "")
