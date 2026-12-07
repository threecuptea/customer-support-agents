# Portions of this file are adapted from [langgraph-interrupt-workflow-template](https://github.com/KirtiJha/langgraph-interrupt-workflow-template)
# Copyright (c) 2025 Kirti Jha
# Licensed under the MIT License (see THIRD_PARTY_LICENSES for full text)

from fastapi.testclient import TestClient
from fastapi import Request

import pytest
from main import app


# IMPORTANT:I cannot use TestClient(app) as a global variable because it won't trigger the FastAPI lifespan context manager 
# without `with` clause as a context manager.  Tests would fail with AttributeError: 'FastAPI' object has no attribute 'state.approval_graph' 
# because the app.state.approval_graph was not never built. It's a very delicate error. 
@pytest.fixture()
def auth_client():
    # `with` triggers the FastAPI lifespan so app.state.approval_graph is built. app instead of router should be the entry point.
    with TestClient(app) as test_client:
        test_client.post("/api/auth", json={"email_addr": "threecuptea@gmail.com"})
        yield test_client


# --- Approval workflow (draft → approve / edit / reject → send) ------------- 
def test_approval_start_drafts_and_pauses(auth_client):
    start = auth_client.post("/api/approval/start", json={"task": "Write a welcome email"})
    assert start.status_code == 200
    data = start.json()
    assert data['requires_input'] is True
    assert data['status'] == 'awaiting_review'
    assert data['draft']
    assert data['revision_count'] == 0    


def test_approval_approve_sends(auth_client):
    thread_id = auth_client.post("/api/approval/start", json={"task": "Write a note"}).json()["thread_id"]
    decide = auth_client.post(
        "/api/approval/decide",
        json={"thread_id": thread_id, "action": "approve"},
    )
    assert decide.status_code == 200
    data = decide.json()
    assert data["requires_input"] is False
    assert data["status"] == "sent"
    assert data["final_output"]


def test_approval_edit_uses_user_content(auth_client):
    thread_id = auth_client.post("/api/approval/start", json={"task": "Write a note"}).json()["thread_id"]
    edited = "This is my hand-edited final version."
    decide = auth_client.post(
        "/api/approval/decide",
        json={"thread_id": thread_id, "action": "edit", "content": edited},
    )
    assert decide.status_code == 200
    data = decide.json()
    assert data["status"] == "sent"
    assert data["final_output"] == edited


def test_approval_reject_redrafts_3times_sent_unresolved_feedback(auth_client):
    thread_id = auth_client.post("/api/approval/start", json={"task": "Write a note"}).json()["thread_id"]
    decide = auth_client.post(
        "/api/approval/decide",
        json={"thread_id": thread_id, "action": "reject", "feedback": "Make it shorter"},
    )
    assert decide.status_code == 200
    data = decide.json()
    # After a reject, the workflow go to 'drafter' node and  a new draft is produced and we pause for review again. 
    # "requires_input": is_interrupted = True,
    # "revision_count": state.get("revision_count", 0) + 1, was incremented by 1 in the 'human_review' of approval_workflow.py
    assert data["requires_input"] is True
    assert data["revision_count"] == 1
    assert data['status'] == 'awaiting_review'

    decide = auth_client.post(
        "/api/approval/decide",
        json={"thread_id": thread_id, "action": "reject", "feedback": "Make it shorter..."},
    )
    data = decide.json()
    assert data["requires_input"] is True
    assert data["revision_count"] == 2
    assert data['status'] == 'awaiting_review'

    decide = auth_client.post(
           "/api/approval/decide",
        json={"thread_id": thread_id, "action": "reject", "feedback": "Make it shorter..."},
    )
    data = decide.json()
    assert data["final_output"]
    assert data['status'] == "sent_with_unresolved_feedback"      