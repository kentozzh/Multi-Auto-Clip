"""Shared MCP wire contract. No SDK, database or engine dependencies."""

from typing import Annotated, Literal

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, JsonValue, ValidationError, create_model,
    TypeAdapter, model_validator,
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True,
                              allow_inf_nan=False)


def optional():
    # Omission is valid, explicit JSON null is not. Drop missing values on export.
    return Field(default_factory=lambda: None)


Id = Annotated[str, Field(min_length=1)]
RequestKey = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[ -~]+$")]
LocalPath = Annotated[str, Field(pattern=r"^[a-zA-Z]:[\\/]")]
Revision = Annotated[int, Field(ge=0)]
Index = Annotated[int, Field(ge=0, le=2**53 - 1)]
Count = Annotated[int, Field(gt=0)]
Variant = Literal["mix", "highlight", "prefixed"]
State = Literal["queued", "importing", "ready", "running", "verifying", "completed",
                "partial", "failed", "blocked"]
TaskState = State | Literal["skipped"]


def unique(items):
    if len(set(items)) != len(items):
        raise ValueError("duplicate entry")
    return items


Unique = Annotated[list[Id], AfterValidator(unique), Field(json_schema_extra={"uniqueItems": True})]


class BatchScope(Strict):
    batch_id: Id


class TaskScope(Strict):
    task_id: Id


Scope = BatchScope | TaskScope


class Episode(Strict):
    index: Index
    file_ref: Id


class Group(Strict):
    title: Annotated[str, Field(min_length=1, max_length=200)]
    episodes: list[Episode] = Field(min_length=1, max_length=200)


class RetryPolicy(Strict):
    transfer_retries: int = Field(default=3, ge=0, le=3)
    service_retries: int = Field(default=3, ge=0, le=3)
    reconcile_retries: int = Field(default=3, ge=0, le=3)
    production_retries: int = Field(default=1, ge=0, le=1)


class EpisodeRange(Strict):
    first: Index
    last: Index

    @model_validator(mode="after")
    def ordered(self):
        if self.last < self.first:
            raise ValueError("reversed episode range")
        return self


class MixRange(EpisodeRange):
    @model_validator(mode="after")
    def multiple(self):
        if self.last == self.first:
            raise ValueError("mix requires two episodes")
        return self


class Mix(Strict):
    mode: Literal["off", "all"] = "all"
    range: MixRange = optional()


class CountedMix(Strict):
    mode: Literal["produce_n", "select_n"]
    count: Count
    range: MixRange = optional()


class Target(Strict):
    mode: Literal["episodes", "half"] = "episodes"


class FixedTarget(Strict):
    mode: Literal["fixed"]
    count: Count


class Highlights(Strict):
    variants: Annotated[list[Literal["highlight", "prefixed"]], AfterValidator(unique)] = Field(
        default=["highlight", "prefixed"], json_schema_extra={"uniqueItems": True}
    )
    target: Target | FixedTarget = optional()
    range: EpisodeRange = optional()


class Options(Strict):
    # Preserve missing top-level fields for the plan's whole-object overrides.
    mix: Mix | CountedMix = optional()
    highlights: Highlights = optional()
    schedule: Literal["auto", "sequential", "staggered", "relay"] = optional()

    @model_validator(mode="after")
    def enabled(self):
        if self.mix and self.mix.mode == "off" and self.highlights and not self.highlights.variants:
            raise ValueError("no output enabled")
        return self


class Override(Strict):
    series_id: Id
    options: Options


def distinct_series(items):
    unique([item.series_id for item in items])
    return items


class Page(Strict):
    cursor: Id = optional()
    limit: int = Field(default=20, ge=1, le=100)


class GetManifest(Page):
    manifest_id: Id
    view: Literal["groups", "files", "issues"] = "groups"
    series_id: Id = optional()


class ValidateManifest(Strict):
    manifest_id: Id
    groups: list[Group] = Field(min_length=1)
    exclude_refs: Unique = optional()


class PreviewBatch(Page):
    manifest_id: Id
    defaults: Options = optional()
    overrides: Annotated[list[Override], AfterValidator(distinct_series)] = optional()
    series_ids: Annotated[Unique, Field(min_length=1)] = optional()
    retry_policy: RetryPolicy = optional()


class ListBatches(Page):
    state: State = optional()
    query: str = optional()
    request_id: RequestKey = optional()


class GetBatch(Page):
    batch_id: Id
    state: TaskState = optional()


class WaitBatch(Strict):
    batch_id: Id
    after_revision: Revision
    timeout_s: int = Field(default=20, ge=1, le=60)


class ImportSeries(Strict):
    manifest_id: Id
    series_id: Id
    request_id: RequestKey
    retry_policy: RetryPolicy = optional()


class StartSeries(Strict):
    task_id: Id
    fingerprint: Id
    request_id: RequestKey
    options: Options = optional()
    retry_policy: RetryPolicy = optional()


class ListTasks(Page):
    batch_id: Id = optional()
    query: str = optional()
    state: TaskState = optional()


class GetTask(Page):
    task_id: Id
    detail: Literal["summary", "episodes", "attempts"] = "summary"


class ListIssues(Page):
    batch_id: Id
    task_id: Id = optional()
    status: Literal["open", "resolved", "all"] = "open"


class RecoverIssue(Strict):
    issue_id: Id
    action: Literal["retry_transfer", "reconcile", "resume", "recheck_delivery"]
    expected_revision: Revision
    request_id: RequestKey


class ListOutputs(Page):
    scope: Scope
    variant: Variant = optional()
    selected_only: bool = False


class RecommendOutputs(Page):
    task_id: Id
    variant: Variant
    count: Count


class GetReport(Page):
    scope: Scope
    detail: Literal["summary", "series", "costs"] = "summary"


_TOOLS = {
    "get_system_status": (Strict, "read", "查询工作台设备、资源和引擎可用性"),
    "scan_directory": (create_model("ScanDirectory", __base__=Strict, root=LocalPath),
                       "snapshot", "扫描本机目录并保存清单，不上传"),
    "parse_sheet": (create_model("ParseSheet", __base__=Strict, path=LocalPath),
                    "snapshot", "解析本机 XLSX 并保存清单，不下载"),
    "get_manifest": (GetManifest, "read", "分页查看清单、文件或异常"),
    "validate_manifest": (ValidateManifest, "snapshot", "校验未解析文件分组并保存新清单"),
    "preview_batch": (PreviewBatch, "snapshot", "保存整批计划并分页预览，不制作"),
    "start_batch": (create_model("StartBatch", __base__=Strict, plan_id=Id, request_id=RequestKey),
                    "write", "受理整份计划并自动导入和制作，可能计费"),
    "list_batches": (ListBatches, "read", "检索批次或按请求键找回记录"),
    "get_batch": (GetBatch, "read", "查询批次统计和逐剧进度"),
    "wait_batch": (WaitBatch, "read", "等待批次变化或停止"),
    "import_series": (ImportSeries, "write", "后台导入并封存单剧，不启动制作"),
    "start_series": (StartSeries, "write", "对已封存单剧启动制作，可能计费"),
    "list_tasks": (ListTasks, "read", "检索当前设备库的单剧任务"),
    "get_task": (GetTask, "read", "查询单剧进度、集序或尝试记录"),
    "list_issues": (ListIssues, "read", "查询异常和可用恢复动作"),
    "recover_issue": (RecoverIssue, "write", "按异常版本登记一次允许的恢复动作"),
    "list_outputs": (ListOutputs, "read", "分页查看交付和精选记录"),
    "recommend_outputs": (RecommendOutputs, "read", "重算单剧推荐，不修改交付"),
    "get_report": (GetReport, "read", "读取批次或单剧报告快照"),
}


# Required success fields. Domain handlers may supply further JSON details.
Record = dict[str, JsonValue]
Rows = list[Record]
Timestamp = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")]
PageData = dict(items=Rows, next_cursor=str | None)
Freshness = dict(stale=bool, updated_at=Timestamp)
ManifestData = dict(manifest_id=Id, group_count=Revision, issue_count=Revision,
                    summary=Record, expires_at=Timestamp)
_REQUIRED = {
    "get_system_status": dict(version=Id, device=Id, engines=Record, keys_configured=Record,
                              resources=Record, modes=list[str], limits=Record, blockers=list[str]),
    "scan_directory": ManifestData,
    "parse_sheet": dict(**ManifestData, row_errors=Rows),
    "get_manifest": dict(**PageData, manifest_id=Id, expires_at=Timestamp),
    "validate_manifest": ManifestData,
    "preview_batch": dict(**PageData, plan_id=Id, expires_at=Timestamp, disk_bytes=Revision | None,
                          unknowns=list[str]),
    "start_batch": dict(batch_id=Id, state=State, revision=Revision, reused=bool,
                        accepted_count=Revision, skipped_count=Revision),
    "list_batches": PageData,
    "get_batch": dict(**PageData, **Freshness, batch_id=Id, state=State, revision=Revision,
                      summary=Record),
    "wait_batch": dict(**Freshness, revision=Revision, changed=bool, settled=bool, summary=Record,
                       next_poll_ms=Revision),
    "import_series": dict(batch_id=Id, task_id=Id),
    "start_series": dict(batch_id=Id, options=Record, revision=Revision),
    "list_tasks": PageData,
    "get_task": dict(**PageData, **Freshness, task_id=Id, state=TaskState, fingerprint=str | None,
                     summary=Record, actions=list[str]),
    "list_issues": PageData,
    "recover_issue": dict(issue_id=Id, revision=Revision),
    "list_outputs": PageData,
    "recommend_outputs": dict(**PageData, shortfall=Revision),
    "get_report": dict(**PageData, summary=Record, final=bool, costs=Record, paths=list[str]),
}


class Payload(Strict):
    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, JsonValue]


_ERRORS = {
    "PLAN_EXPIRED": ("计划已过期", "preview_batch"),
    "MANIFEST_EXPIRED": ("清单已过期", "rescan"),
    "CURSOR_EXPIRED": ("游标已过期", "restart_page"),
    "ANALYSIS_EXPIRED": ("分析记录已过期", "list_outputs"),
    "SOURCE_CHANGED": ("来源已变化", "revalidate"),
    "DEVICE_MISMATCH": ("设备库不匹配", "stop"),
    "SUBMISSION_UNKNOWN": ("提交回执待核实", "reconcile"),
    "REVISION_CONFLICT": ("异常版本已变化", "list_issues"),
    "RETRY_EXHAUSTED": ("重试已用尽", "get_report"),
    "UNSUPPORTED_OPTIONS": ("不支持此制作配置", "preview_batch"),
    "IDEMPOTENCY_CONFLICT": ("请求键与原请求不匹配", "list_batches"),
    "NOT_FOUND": ("找不到记录", "check_id"),
    "ACCESS_DENIED": ("访问被拒绝", "stop"),
    "INVALID_SOURCE": ("素材无效", "revalidate"),
    "SERVICE_UNAVAILABLE": ("工作台暂不可用", "get_system_status"),
    "INTERNAL_ERROR": ("工作台处理失败", "get_system_status"),
}
RefName = Literal["manifest_id", "plan_id", "batch_id", "task_id", "series_id", "issue_id", "output_id"]
RefId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")]


_REF = TypeAdapter(tuple[RefName, RefId])


class Error(Strict):
    model_config = ConfigDict(json_schema_extra={
        "oneOf": [
            {"properties": {"code": {"const": code}, "message": {"const": message},
                            "next_action": {"const": action}}}
            for code, (message, action) in _ERRORS.items()
        ]
    })
    code: Literal[tuple(_ERRORS)]
    message: str
    retryable: bool
    next_action: str
    refs: dict[RefName, RefId]

    @model_validator(mode="after")
    def approved_text(self):
        if (self.message, self.next_action) != _ERRORS[self.code]:
            raise ValueError("unapproved error text")
        return self


def business_error(code: str, *, retryable: bool = False, **refs: str) -> dict:
    """Use only service-generated UUID4 references. Never forward exception text."""
    if code not in _ERRORS:
        raise ValueError("unknown business error")
    message, action = _ERRORS[code]
    safe_refs = {}
    for item in refs.items():
        try:
            key, value = _REF.validate_python(item, strict=True)
        except ValidationError:
            continue
        safe_refs[key] = value
    if type(retryable) is not bool:
        raise ValueError("invalid retry flag")
    return Error(code=code, message=message, next_action=action, retryable=retryable,
                 refs=safe_refs).model_dump()


class Result(Strict):
    ok: bool
    data: Record | None
    warnings: list[Literal["STALE", "PARTIAL_COST", "PARTIAL_DELIVERY", "SCHEDULE_FALLBACK"]]
    error: Error | None


def _response_model(name, fields):
    payload = create_model(f"{name}_data", __base__=Payload, **fields)
    return create_model(f"{name}_result", __base__=Result, data=payload | None)


_RESPONSES = {name: _response_model(name, fields) for name, fields in _REQUIRED.items()}


def _output_schema(name):
    output = _RESPONSES[name].model_json_schema()
    output["oneOf"] = [
        {"properties": {"ok": {"const": ok}, "data": {"type": "object" if ok else "null"},
                        "error": {"type": "null" if ok else "object"}}}
        for ok in (True, False)
    ]
    return output


def catalog() -> list[dict]:
    return [
        dict(name=name, description=description, side_effect=effect,
             annotations={"readOnlyHint": effect == "read"},
             inputSchema=model.model_json_schema(), outputSchema=_output_schema(name))
        for name, (model, effect, description) in _TOOLS.items()
    ]


def validate_call(name: str, args: dict) -> dict:
    if not isinstance(name, str) or name not in _TOOLS:
        raise ValueError("unknown tool")
    try:
        return _TOOLS[name][0].model_validate(args).model_dump(exclude_none=True)
    except ValidationError:
        raise ValueError("invalid tool arguments") from None


def result(data: dict | None, warnings: list[str], error: dict | None, *, name: str | None = None) -> dict:
    """Gateway must pass name to enforce tool-specific success fields."""
    if (data is None) == (error is None):
        raise ValueError("expected exactly one of data and error")
    model = Result if name is None else _RESPONSES.get(name)
    if model is None:
        raise ValueError("unknown tool")
    try:
        response = model(ok=error is None, data=data, warnings=warnings, error=error)
    except ValidationError:
        raise ValueError("invalid tool result") from None
    return response.model_dump()
