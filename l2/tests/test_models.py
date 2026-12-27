from typing import get_args

import pytest
from pydantic import ValidationError

from agentloop import models


def test_event_types_are_the_spec_table():
    assert models.EVENT_TYPES == {
        "run.status", "loop.selected", "progress", "plan.updated", "llm.token", "llm.thinking",
        "session.updated", "tool.started", "tool.finished", "tool.error", "approval.requested",
        "approval.resolved", "subagent.spawned", "subagent.finished", "usage.updated",
        "limit.reached", "context.compacted", "evaluation", "memory.error", "run.result",
    }


def test_statuses_and_pause_reasons():
    assert set(get_args(models.RunStatus)) == {
        "queued", "running", "awaiting_approval", "pausing", "paused", "completed", "failed", "aborted",
    }
    assert models.ACTIVE_STATUSES == {"queued", "running", "awaiting_approval", "pausing", "paused"}
    assert set(get_args(models.PauseReason)) == {
        "user_stop", "limit_steps", "limit_tokens", "limit_time", "server_restart",
        "edit_pending", "llm_error", "state_unavailable",
    }


@pytest.mark.parametrize(
    "type_,data,transient",
    [
        ("llm.token", {"final": False}, True),
        ("llm.thinking", {}, True),
        ("llm.token", {"final": True}, False),
        ("progress", {}, False),
    ],
)
def test_transient(type_, data, transient):
    assert models.TRANSIENT({"type": type_, "data": data}) is transient


@pytest.mark.parametrize(
    "model,body",
    [
        (models.CreateRun, {"prompt": ""}),
        (models.ApprovalIn, {"decision": "void"}),
        (models.PatchSession, {"title": ""}),
        (models.PatchSession, {"title": "x" * 101}),
        (models.LimitsIn, {"steps": 0}),
        (models.LimitsIn, {"tokens": -1}),
        (models.LimitsIn, {"time_seconds": 0}),
    ],
)
def test_request_models_reject(model, body):
    with pytest.raises(ValidationError):
        model(**body)


@pytest.mark.parametrize(
    "model,body",
    [
        (models.EditIn, {"prompt": ""}),
        (models.ResumeIn, {"edit_prompt": ""}),
        (models.CreateRun, {"prompt": "p", "lop": "react"}),
        (models.CreateRun, {"prompt": "p", "limits": {"step": 3}}),
        (models.ResumeIn, {"edit_promt": "x"}),
        (models.EditIn, {"prompt": "p", "extra": 1}),
        (models.ApprovalIn, {"decision": "approve", "reson": "x"}),
        (models.PatchSession, {"title": "t", "title_source": "auto"}),
        (models.LimitsIn, {"step": 3}),
    ],
)
def test_request_models_reject_empty_edits_and_unknown_keys(model, body):
    with pytest.raises(ValidationError):
        model(**body)


def test_resume_needs_no_edit_prompt():
    assert models.ResumeIn().edit_prompt is None
