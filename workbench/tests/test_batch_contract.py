import json

import pytest


def test_catalog_exact():
    from workbench.mcp_contract import catalog

    # Required fields before |, optional fields after it.
    expected = {
        "get_system_status": "|",
        "scan_directory": "root|",
        "parse_sheet": "path|",
        "get_manifest": "manifest_id|view series_id cursor limit",
        "validate_manifest": "manifest_id groups|exclude_refs",
        "preview_batch": "manifest_id|defaults overrides series_ids retry_policy cursor limit",
        "start_batch": "plan_id request_id|",
        "list_batches": "|state query request_id cursor limit",
        "get_batch": "batch_id|state cursor limit",
        "wait_batch": "batch_id after_revision|timeout_s",
        "import_series": "manifest_id series_id request_id|retry_policy",
        "start_series": "task_id fingerprint request_id|options retry_policy",
        "list_tasks": "|batch_id query state cursor limit",
        "get_task": "task_id|detail cursor limit",
        "list_issues": "batch_id|task_id status cursor limit",
        "recover_issue": "issue_id action expected_revision request_id|",
        "list_outputs": "scope|variant selected_only cursor limit",
        "recommend_outputs": "task_id variant count|cursor limit",
        "get_report": "scope|detail cursor limit",
    }
    writes = {"start_batch", "start_series", "import_series", "recover_issue"}
    snapshots = {"scan_directory", "parse_sheet", "validate_manifest", "preview_batch"}
    tools = json.loads(json.dumps(catalog()))
    assert len(tools) == len(expected) == 19
    assert {tool["name"] for tool in tools} == set(expected)
    for tool in tools:
        name = tool["name"]
        effect = "write" if name in writes else "snapshot" if name in snapshots else "read"
        assert tool["side_effect"] == effect
        assert tool["annotations"]["readOnlyHint"] == (effect == "read")
        schema = tool["inputSchema"]
        required, optional = expected[name].split("|")
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema.get("required", [])) == set(required.split())
        assert set(schema["properties"]) == set(required.split() + optional.split())
        output = tool["outputSchema"]
        assert output["type"] == "object" and output["additionalProperties"] is False
        assert set(output["required"]) == {"ok", "data", "warnings", "error"}
        assert len(output["oneOf"]) == 2
        assert set(output["$defs"]["Error"]["required"]) == {
            "code", "message", "retryable", "next_action", "refs"
        }


@pytest.mark.parametrize("name,args", [
    ("unknown", {}),
    ("get_system_status", {"force": False}),
    ("start_batch", {"plan_id": "p", "request_id": ""}),
    ("start_batch", {"plan_id": "p", "request_id": "a" * 129}),
    ("list_batches", {"request_id": "a\n"}),
    ("list_outputs", {"scope": {"batch_id": "b", "task_id": "t"}}),
    ("get_report", {"scope": {}}),
    ("list_outputs", {"scope": {"task_id": "t"}, "selected_only": 1}),
    ("list_tasks", {"limit": 101}),
    ("list_batches", {"state": "skipped"}),
    ("list_batches", {"cursor": None}),
    ("wait_batch", {"batch_id": "b", "after_revision": 0, "timeout_s": 61}),
    ("recommend_outputs", {"task_id": "t", "variant": "mix", "count": True}),
    ("scan_directory", {"root": "relative"}),
    ("preview_batch", {"series_ids": []}),
    ("preview_batch", {"series_ids": ["a", "a"]}),
    ("preview_batch", {"retry_policy": {"production_retries": 2}}),
    ("preview_batch", {"defaults": {"mix": {"mode": "all", "count": 1}}}),
    ("preview_batch", {"defaults": {"mix": {"mode": "produce_n"}}}),
    ("preview_batch", {"defaults": {"mix": {"mode": "select_n", "count": True}}}),
    ("preview_batch", {"defaults": {"mix": {"range": {"first": 1, "last": 1}}}}),
    ("preview_batch", {"defaults": {"highlights": {"target": {"mode": "fixed"}}}}),
    ("preview_batch", {"defaults": {"highlights": {"variants": ["highlight"] * 2}}}),
    ("preview_batch", {"overrides": [{"series_id": "s", "options": {}}] * 2}),
    ("preview_batch", {"defaults": {"mix": {"mode": "off"}, "highlights": {"variants": []}}}),
    ("validate_manifest", {"manifest_id": "m", "groups": [
        {"title": "a", "episodes": [{"index": 2**53, "file_ref": "x"}]}]}),
])
def test_reject_invalid_call(name, args):
    from workbench.mcp_contract import validate_call

    if name == "preview_batch":
        args = {"manifest_id": "m", **args}
    with pytest.raises(ValueError):
        validate_call(name, args)


def test_defaults_and_sparse_override():
    from workbench.mcp_contract import validate_call

    assert validate_call("list_batches", {}) == {"limit": 20}
    assert validate_call("wait_batch", {"batch_id": "b", "after_revision": 0})["timeout_s"] == 20
    args = {"manifest_id": "m", "defaults": {"mix": {"mode": "produce_n", "count": 2}},
            "overrides": [{"series_id": "s", "options": {"schedule": "relay"}}]}
    assert validate_call("preview_batch", args) == dict(args, limit=20)
    assert validate_call("scan_directory", {"root": r"C:\video"}) == {"root": r"C:\video"}


def test_result_exclusive_and_safe():
    from workbench.mcp_contract import result

    error = dict(code="PLAN_EXPIRED", message="计划已过期", next_action="preview_batch",
                 retryable=False, refs={"plan_id": "00000000-0000-4000-8000-000000000001"})
    assert result({}, [], None) == dict(ok=True, data={}, warnings=[], error=None)
    assert result(None, [], error) == dict(ok=False, data=None, warnings=[], error=error)
    for data, problem in [({}, error), (None, None), (None, {}), ({"bad": b"x"}, None),
                          (None, dict(error, token="secret")), (None, dict(error, retryable=0)),
                          (None, dict(error, message="https://example.invalid/?sig=secret"))]:
        with pytest.raises(ValueError) as exc:
            result(data, [], problem)
        assert "secret" not in str(exc.value)


def test_diagnostics_are_allowlisted():
    from workbench.mcp_contract import business_error, result

    error = business_error("PLAN_EXPIRED")
    for field, value in [("message", "API key abc123"), ("next_action", "abc123"),
                         ("refs", {"task_id": "abc123"}), ("code", "ABC123")]:
        with pytest.raises(ValueError) as exc:
            result(None, [], dict(error, **{field: value}))
        assert "abc123" not in str(exc.value)
    with pytest.raises(ValueError):
        result({}, ["abc123"], None)


def test_published_diagnostics_and_filtered_refs():
    from jsonschema import Draft202012Validator
    from workbench.mcp_contract import business_error, catalog, result

    valid = "00000000-0000-4000-8000-000000000001"
    error = business_error("PLAN_EXPIRED", plan_id=valid)
    envelope = result(None, [], error)
    for tool in catalog():
        validator = Draft202012Validator(tool["outputSchema"])
        validator.validate(envelope)
        for change in ({"message": "API key abc123"}, {"next_action": "abc123"},
                       {"code": "SOURCE_CHANGED"}, {"next_action": "stop"},
                       {"refs": {"abc123": valid}}, {"refs": {"plan_id": "abc123"}}):
            assert not validator.is_valid(dict(envelope, error=dict(error, **change)))
    assert business_error("PLAN_EXPIRED", plan_id=valid, task_id="abc123", abc123=valid) == error


def test_success_schema_per_tool():
    from jsonschema import Draft202012Validator
    from workbench.mcp_contract import catalog, result

    schemas = {tool["name"]: Draft202012Validator(tool["outputSchema"]) for tool in catalog()}
    for validator in schemas.values():
        validator.check_schema(validator.schema)
        assert not validator.is_valid(result({}, [], None))
    samples = {
        "start_batch": dict(batch_id="b", state="queued", revision=1, reused=False,
                            accepted_count=2, skipped_count=0),
        "wait_batch": dict(revision=1, changed=False, settled=False, summary={},
                           stale=False, updated_at="2026-12-29T12:00:00Z", next_poll_ms=1000),
    }
    for name, sample in samples.items():
        schemas[name].validate(result(sample, [], None, name=name))
        for key in sample:
            incomplete = sample.copy()
            del incomplete[key]
            assert not schemas[name].is_valid(result(incomplete, [], None))
            with pytest.raises(ValueError):
                result(incomplete, [], None, name=name)
