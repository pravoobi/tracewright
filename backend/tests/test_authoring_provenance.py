"""Phase 4a: provenance persistence and the audit export, without a database."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from backend.src.authoring import persistence
from backend.src.authoring.types import AgentInfo, Provenance, StepResult

TENANT = str(uuid.uuid4())


class FakeSession:
    def __init__(self, *results):
        self.added, self.flushed, self._results = [], 0, list(results)

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushed += 1

    async def scalars(self, stmt):
        return _Result(self._results.pop(0))


class _Result(list):
    def all(self):
        return list(self)


def _prov(**over):
    base = dict(
        backend="acp", auth_mode="local_user_cli", prompt_template_hash="p" * 64,
        started_at="2026-12-05T10:00:00+00:00", finished_at="2026-12-05T10:00:20+00:00",
        agent=AgentInfo("claude-agent-acp", "0.114.0"), model_id="claude-sonnet-5-5",
        transcript_hash="t" * 64, tool_call_count=3, denied_tool_requests=1,
    )
    base.update(over)
    return Provenance(**base)


def test_output_hash_is_stable_and_order_independent():
    assert persistence.output_hash({"a": 1, "b": 2}) == persistence.output_hash({"b": 2, "a": 1})
    assert persistence.output_hash("x") != persistence.output_hash("y")
    assert len(persistence.output_hash("x")) == 64


async def test_record_run_maps_provenance_and_stores_the_transcript_per_tenant(tmp_path, monkeypatch):
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b'{"m":1}\n')
    uploaded = {}
    monkeypatch.setattr("backend.src.storage.files.upload_file", lambda key, data, content_type="": uploaded.update(key=key, data=data))
    session = FakeSession()
    result = StepResult({"test_cards": []}, _prov(transcript_path=str(transcript)))
    row = await persistence.record_run(session, TENANT, "plan", result, subject="checkout", doc_version="2.4")
    assert session.added == [row] and session.flushed == 1
    assert (row.step, row.backend, row.auth_mode, row.model_id) == ("plan", "acp", "local_user_cli", "claude-sonnet-5-5")
    assert (row.agent_name, row.agent_version, row.subject, row.doc_version) == ("claude-agent-acp", "0.114.0", "checkout", "2.4")
    assert (row.tool_call_count, row.denied_tool_requests, row.cache_hit) == (3, 1, False)
    assert row.output_hash == persistence.output_hash({"test_cards": []})
    assert row.started_at < row.finished_at and row.started_at.tzinfo is not None
    # transcript went to this tenant's prefix, the local copy is gone, the row keeps hash + key
    assert uploaded["key"] == f"authoring-transcripts/{TENANT}/{row.id}.jsonl" and uploaded["data"] == b'{"m":1}\n'
    assert row.transcript_ref == uploaded["key"] and row.transcript_hash == "t" * 64
    assert not transcript.exists()


async def test_failed_transcript_upload_keeps_the_local_file(tmp_path, monkeypatch):
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b"x")

    def boom(*a, **k):
        raise ConnectionError("minio down")

    monkeypatch.setattr("backend.src.storage.files.upload_file", boom)
    row = await persistence.record_run(FakeSession(), TENANT, "spec", StepResult("code", _prov(transcript_path=str(transcript))))
    assert row.transcript_ref == f"local:{transcript}" and transcript.exists()


async def test_api_backend_run_has_no_agent_or_transcript():
    p = _prov(backend="api", auth_mode="api_key", agent=None, transcript_hash=None, tool_call_count=0, denied_tool_requests=0)
    row = await persistence.record_run(FakeSession(), TENANT, "plan", StepResult({}, p))
    assert (row.agent_name, row.transcript_hash, row.transcript_ref) == (None, None, None)
    assert persistence.run_summary(row)["agent"] is None


async def test_output_override_hashes_the_file_as_written():
    row = await persistence.record_run(FakeSession(), TENANT, "spec", StepResult("generated", _prov()), output="rebased")
    assert row.output_hash == persistence.output_hash("rebased") != persistence.output_hash("generated")


def test_run_summary_none_means_unknown():
    assert persistence.run_summary(None) is None


async def test_audit_export_shape_and_unknown_provenance_for_old_cards():
    run = SimpleNamespace(
        id=uuid.uuid4(), step="plan", backend="acp", agent_name="claude-agent-acp", agent_version="0.114.0",
        model_id="m", auth_mode="local_user_cli", prompt_template_hash="p", transcript_hash="t", transcript_ref="k",
        output_hash="o", tool_call_count=2, denied_tool_requests=0, cache_hit=False, source_run_id=None, doc_version="2.4",
        started_at=datetime(2026, 12, 5, tzinfo=timezone.utc), finished_at=datetime(2026, 12, 5, 0, 1, tzinfo=timezone.utc),
    )
    new = SimpleNamespace(id=uuid.uuid4(), test_id="TC-1", title="new", introduced_in_version="2.4", approval_status="approved",
                          approved_by="qa-lead", approved_at=datetime(2026, 12, 6, tzinfo=timezone.utc), edit_count=1, heal_count=0,
                          playwright_code_path="tests/x.spec.ts", plan_run_id=run.id, spec_run_id=None)
    old = SimpleNamespace(id=uuid.uuid4(), test_id="TC-0", title="old", introduced_in_version="1", approval_status="pending",
                          approved_by=None, approved_at=None, edit_count=0, heal_count=0, playwright_code_path=None,
                          plan_run_id=None, spec_run_id=None)
    links = [SimpleNamespace(test_card_id=new.id, linked_type="chunk", linked_logical_id="REQ-a", link_reason="AC coverage"),
             SimpleNamespace(test_card_id=new.id, linked_type="bug", linked_logical_id="BUG-7", link_reason="regression guard")]
    export = await persistence.build_audit_export(FakeSession([old, new], links, [run], []), TENANT)
    by_id = {c["test_id"]: c for c in export["cards"]}
    assert by_id["TC-1"]["approved_by"] == "qa-lead" and by_id["TC-1"]["edit_count"] == 1
    assert [t["logical_id"] for t in by_id["TC-1"]["traceability"]] == ["BUG-7", "REQ-a"]
    assert by_id["TC-1"]["plan_provenance"]["model_id"] == "m" and by_id["TC-1"]["spec_provenance"] is None
    assert by_id["TC-0"]["plan_provenance"] is None and by_id["TC-0"]["spec_provenance"] is None  # unknown, not invented
    assert export["tenant_id"] == TENANT
