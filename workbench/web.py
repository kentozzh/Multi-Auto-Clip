"""Same-origin workbench, no public listener or browser automation."""

from contextlib import closing as remote_context
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, SecretStr
from starlette.requests import ClientDisconnect

from .batch_runner import busy
from .credentials import AccountRejected
from .mcp_gateway import CALL, CATALOG, install_gateway
from .contracts import check, clean, options
from .focus import prepare
from .selection import candidates, compare_frames, recommend
from .progress import dashboard, queue_forecast
from .resources import disk_prices
from .retention import cancel_draft
from .source_clock import previous_issues, source_issues
from .delivery import deliver, export, recover_archives
from .intake import (
    bind_receipt,
    MAX_SHEET,
    Changed,
    checksum,
    Gate,
    draft,
    publish,
    read_sheet,
    receive,
    stamp,
    urls,
    valid,
)
from .transfer import Transfer, remote


class New(BaseModel):
    model_config = ConfigDict(strict=True)
    title: str
    first: int = 1
    names: list[str] = []
    manual: bool = False
    links: str = ""


class DeviceChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device: Literal["cpu", "gpu"]


class KeyChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: Literal["environment", "custom"]
    key: SecretStr = SecretStr("")


class Submission(BaseModel):
    model_config = ConfigDict(strict=True)
    fingerprint: str
    a: bool
    b: bool
    target: int = 1
    variants: list[str] = ["highlight"]
    mode: str | None = None
    paid: bool = False
    focused: bool = False


class ClipID(BaseModel):
    model_config = ConfigDict(strict=True)
    job: str
    variant: str
    label: str


class Pair(BaseModel):
    left: str
    right: str


class Reuse(BaseModel):
    model_config = ConfigDict(strict=True)
    first: int
    last: int
    title: str


class Mark(ClipID):
    ms: int
    text: str


def streamed(request):
    it = request.stream().__aiter__()
    while True:
        try:
            yield anyio.from_thread.run(it.__anext__)
        except StopAsyncIteration:
            break


def create(c, root, port, *, api_key=None, base=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    db = c.db
    if api_key is not None:
        c.mcp_key_configured = api_key.status()["configured"]
        if db is not None and not c.mcp_key_configured:
            c.account_gate(True)
    address = f"127.0.0.1:{port}"
    ui = Path(__file__).parent / "static"
    writes = 0
    stopping = False
    lifecycle = Lock()

    def begin_shutdown():
        # Synchronize the stop-file watcher with request admission. No write
        # may slip in between an idle decision and Uvicorn draining requests.
        nonlocal stopping
        with lifecycle:
            if writes or (db is not None and busy(db)
                          and not (c.next_device == c.device and c.can_replace_blocked_key())):
                return False
            stopping = True
            return True

    app.state.begin_shutdown = begin_shutdown
    if base is None and db is not None:
        base = db.root
    if base is not None:
        install_gateway(app, c, base, port)

    @app.middleware("http")
    async def local(request: Request, call_next):
        nonlocal writes
        h = request.headers
        internal = (request.method, request.scope["path"]) in {("GET", CATALOG), ("POST", CALL)}
        if (
            h.get("host") != address
            or (internal and "origin" in h)
            or h.get("origin", "http://" + address) != "http://" + address
            or (not internal and request.method != "GET" and h.get("x-workbench") != "1")
        ):
            return Response(status_code=403)
        if not internal and request.method == "POST" and (
            not h.get("content-length", "").isdigit()
            or int(h["content-length"]) > MAX_SHEET
        ):
            return Response(status_code=413)
        writing = request.method != "GET"
        if writing:
            with lifecycle:
                if stopping or c.next_device:
                    return JSONResponse({"detail": "正在重启服务，请稍后刷新"}, 409)
                writes += 1
        try:
            r = await call_next(request)
        finally:
            if writing:
                with lifecycle:
                    writes -= 1
        r.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
            }
        )
        return r

    @app.exception_handler(Gate)
    @app.exception_handler(RequestValidationError)
    @app.exception_handler(httpx.HTTPError)
    @app.exception_handler(OSError)
    async def explain(request, exc):
        return JSONResponse(
            {
                "detail": str(exc)
                if isinstance(exc, Gate)
                else "请检查参数、磁盘和服务状态"
            },
            422,
        )

    app.mount("/static", StaticFiles(directory=ui, check_dir=False))

    @app.get("/settings")
    def local_settings():
        return FileResponse(ui / "settings.html")

    @app.get("/api/hardware")
    def hardware_report():
        from .hardware import report
        from .performance import REVIEW, MIX

        return report(parallel=REVIEW, relay=REVIEW and not MIX)

    def require_idle(*, replacing_key=False):
        if writes != 1 or c.next_device or (db is not None and busy(db)
                and not (replacing_key and c.can_replace_blocked_key())):
            raise Gate("仍有任务、传输或待处理操作，请等工作台空闲后再切换")

    @app.post("/api/api-key/test")
    async def test_key(choice: KeyChoice):
        if api_key is None:
            raise Gate("当前实例不支持测试 API Key")
        key = choice.key.get_secret_value()
        active = choice.source == api_key.source and (not key or key.strip() == api_key.value)
        try:
            await api_key.check_connection(choice.source, key)
        except AccountRejected:
            if active:
                c.account_gate(True)
            raise
        if active:
            c.account_gate(False)
        return {"ok": True}

    @app.post("/api/api-key")
    async def change_key(choice: KeyChoice):
        if api_key is None:
            raise Gate("当前实例不支持配置 API Key")
        require_idle(replacing_key=True)
        api_key.save(choice.source, choice.key.get_secret_value())
        c.next_device = c.device
        return {"switching": c.device}

    if db is None:
        # No credential yet. Do not start workers or resume previous jobs.
        app.get("/")(local_settings)

        @app.get("/api/services")
        def setup():
            return {"api_key": api_key.status(), "package": __package__, "device": c.device,
                    "switchable": False, "switching": c.next_device, "online": {"a": False, "b": False}}

        @app.get("/api/tasks")
        def empty_queue():
            return []

        return app

    locks = db.locks
    links = {}

    def require_web_draft(key):
        with db.tx(False) as con:
            if con.execute("SELECT 1 FROM mcp_links WHERE desk_task=?", (key,)).fetchone():
                raise Gate("请通过 MCP 管理该任务")

    def received(key):
        return {
            e["details"]["index"]: e["details"]
            for e in db.events(key)
            if e["type"] == "received"
        }

    def view(key, compact=False):
        r = db.view(key)
        receipts = None if r["sealed"] else received(key)
        r["received"] = [
            e["episode_index"]
            for e in r["plan"]["episodes"]
            if (receipts is None or e["episode_index"] in receipts)
            and (db.sources / key / f"{e['episode_index']}.media").is_file()
        ]
        r["issues"] = valid(r["plan"])
        r["modes"] = c.schedules(r["plan"])
        if c.library:
            r["library"] = c.library.stats(key)
        r["marks"] = db.marks(key)
        if r["sealed"] and not r["choice"]:
            r["disk"] = disk_prices(r["plan"])
            r["plan"].setdefault("warnings", []).extend(previous_issues(db, r["plan"]["episodes"]))
        if (not c.multi and r["latest"] and r["choice"] and r["choice"]["sides"] == ["a"]
                and r["latest"][0]["state"] in ("waiting", "delayed")):
            r["queue"] = queue_forecast(db, key)
        for attempt in r["attempts"]:
            if attempt["side"] == "a" and attempt["batch"] and not r.get("library", {}).get("analysis_expired"):
                issues = source_issues(db.root, attempt["batch"])
                if issues:
                    attempt["live"]["issues"] = issues
        return dashboard(r, compact)

    def register(plan, items=None, intake=None):
        key = db.add(plan, intake)
        if items:
            with db.tx() as con:
                for i, url in enumerate(items, plan["first"]):
                    db.event(
                        con, key, "source_ref", index=i, identity=stamp([key, url])
                    )
            links[key] = items
        return view(key)

    @app.get("/api/services")
    def services():
        status = {}
        for s in "ab":
            try:
                c.client(s, c.bindings[s], True)
                status[s] = True
            except (httpx.HTTPError, KeyError, ValueError):
                status[s] = False
        return {"online": status, "bindings": c.bindings, "mode": c.default_mode,
                "account_blocked": c.account_blocked,
                "api_key": api_key.status() if api_key else {},
                "device": c.device, "switchable": c.switchable, "switching": c.next_device,
                "package": __package__, "library": c.library is not None, "review": c.review}

    @app.post("/api/device")
    async def switch_device(choice: DeviceChoice):
        if not c.switchable:
            raise Gate("当前实例不支持切换版本")
        if choice.device != c.device:
            # This handler and the request counter run on the same event loop.
            require_idle()
            c.next_device = choice.device
        return {"device": c.device, "switching": c.next_device}

    @app.post("/api/new")
    def new(args: New):
        if args.links:
            return register(*urls(args.title, args.first, args.links))
        return register(draft(args.title, args.first, args.names, args.manual))

    @app.post("/api/{key}/reuse")
    def reuse(key: str, args: Reuse):
        if not c.library:
            raise Gate("历史引用未启用")
        with locks[key]:
            return view(c.library.reuse(key, args.first, args.last, args.title))

    @app.post("/api/sheet")
    def sheet(request: Request):
        groups, errors = read_sheet(b"".join(streamed(request)))
        intake = uuid4().hex
        return {"tasks": [register(p, v, intake) for p, v in groups], "errors": errors}

    @app.get("/api/tasks")
    def tasks(page: int | None = None, limit: int = 20, q: str = ""):
        return db.summaries(page, limit, q)

    @app.get("/api/task/{key}")
    def task(key: str, compact: bool = False):
        return view(key, compact)

    @app.get("/api/task/{key}/selection")
    def selection(key: str, limit: int = 10):
        return recommend(candidates(db, db.view(key)), limit)

    @app.post("/api/{key}/compare")
    def compare(key: str, pair: Pair):
        row = db.view(key)
        records = candidates(db, row)
        ranks = recommend(records, 1)
        if not any(x["ref"] == pair.left and x.get("similar") == pair.right for x in ranks["items"]):
            raise Gate("对照片已变化，请重新选片")
        by_ref = {x["ref"]: x for x in records}

        def source(x):
            aid, index = map(int, x["ref"].split("/"))
            r, a, item = clip(key, aid, index)
            check(item["job"] == x["job"] and item["label"] == x["label"])
            path = deliver(db, root, r, a, item)
            check(checksum(path) == x["sha"])
            return path

        left, right = by_ref[pair.left], by_ref[pair.right]
        return compare_frames(left, right, source(left), source(right))

    @app.get("/api/task/{key}/report")
    def report(key: str):
        return {"task": view(key), "events": db.events(key)}

    @app.post("/api/{key}/refresh")
    def refresh(key: str):
        # Only query known, terminal batch IDs. Never post a fresh production request.
        with locks[key]:
            r = db.view(key)
            for a in r["latest"]:
                if a["state"] == "done" and a["batch"]:
                    state, live = c.inspect(r, a, a["batch"])
                    if state != "done":
                        raise Gate("原生任务状态已变化，请核查批次")
                    recover_archives(db, root, r, a, live)
                    if a["side"] == "a":
                        prior = a["live"].get("history", {})
                        current = live.get("history", {})
                        jobs = {j["job"] for j in live["items"]}
                        if jobs - current.keys():
                            live["history_pending"] = True
                            live["history"] = {
                                k: v for k, v in (prior | current).items() if k in jobs
                            }
                    db.update(a["id"], "done", live=live, expect="done")
        return view(key)

    @app.put("/api/{key}/episode/{index}")
    def episode(key: str, index: int, request: Request):
        require_web_draft(key)
        with locks[key]:
            r = view(key)
            if r["sealed"] or index not in {
                e["episode_index"] for e in r["plan"]["episodes"]
            }:
                raise Gate("集号无效或清单已封存")
            path = db.sources / key / f"{index}.media"
            if path.exists():
                if index in r["received"]:
                    raise Gate(f"第 {index} 集已接收，请勿覆盖")
                orphan = path.with_name(uuid4().hex + ".orphan")
                path.rename(orphan)
                db.record(key, "orphan", index=index, name=orphan.name)
            if r["plan"]["source"] != "files":
                replacement = (
                    b"".join(streamed(request)).decode("utf8").strip()
                    if int(request.headers.get("content-length", "0"))
                    in range(1, 32769)
                    else ""
                )
                if replacement:
                    _, values = urls("补传", index, replacement)
                    if len(values) != 1:
                        raise Gate("仅可补一集")
                    group = links.setdefault(key, [None] * len(r["plan"]["episodes"]))
                    identities = {
                        e["details"]["index"]: e["details"]["identity"]
                        for e in db.events(key)
                        if e["type"] == "source_ref"
                    }
                    identity = stamp([key, values[0]])
                    if any(
                        k != index and v == identity for k, v in identities.items()
                    ) or (
                        values[0] in group
                        and group.index(values[0]) != index - r["plan"]["first"]
                    ):
                        raise Gate("直链重复")
                    db.record(key, "source_ref", index=index, identity=identity)
                    group[index - r["plan"]["first"]] = values[0]
                url = links.get(key, [None] * len(r["plan"]["episodes"]))[
                    index - r["plan"]["first"]
                ]
                if not url:
                    raise Gate("请重新提供缺失集的直链")
                t = Transfer(db, key, "public", index)
                with remote_context(remote(url, index, t)) as blocks:
                    info = receive(db.sources / key, index, blocks, library=c.library)
            else:
                size = request.headers.get("content-length", "")
                if not size.isdigit():
                    raise Gate("缺少文件大小")
                t = Transfer(db, key, "upload", index)
                t.begin()
                try:
                    info = receive(
                        db.sources / key,
                        index,
                        streamed(request),
                        int(size),
                        t.observe,
                        library=c.library,
                    )
                except ClientDisconnect:
                    t.retry = True
                    raise Gate("上传中断，请补传") from None
                finally:
                    t.finish(t.retry)
            db.record(key, "received", index=index, **info)
            return info

    @app.post("/api/{key}/seal")
    def seal(key: str):
        require_web_draft(key)
        with locks[key]:
            r = view(key)
            if not r["sealed"]:
                receipts = received(key)
                for ep in r["plan"]["episodes"]:
                    i = ep["episode_index"]
                    if i not in receipts:
                        raise Gate(f"第 {i} 集缺少接收记录，请补传")
                    bind_receipt(ep, receipts[i])
                try:
                    db.seal(
                        key, publish(db.sources / key, r["plan"], library=c.library)
                    )
                except Changed as exc:
                    path = db.sources / key / f"{exc.index}.media"
                    orphan = path.with_name(uuid4().hex + ".orphan")
                    path.rename(orphan)
                    db.record(key, "changed", index=exc.index, name=orphan.name)
                    raise
                links.pop(key, None)
        return view(key)

    @app.post("/api/{key}/cancel")
    def cancel(key: str):
        # cancel_draft checks managed ownership in the same transaction as cancellation.
        pending = cancel_draft(db, c.library, key)
        links.pop(key, None)
        return {"pending": pending}

    @app.post("/api/{key}/confirm")
    def confirm(key: str, args: Submission):
        require_web_draft(key)
        row = db.view(key)
        p = row["plan"]
        f = p.get("focus")
        if args.focused != bool(f) or (f and f["binding"] != c.bindings[f["side"]]):
            raise Gate("请重新核对重做范围及实例")
        if not args.paid and not (f and f["side"] == "b"):
            raise Gate("请确认模型费用")
        if c.library and c.library.stats(key)["quarantined"]:
            raise Gate("母本已隔离")
        mode = args.mode
        if mode is None:
            mode = (row["choice"] or {}).get("mode") or (
                c.schedules(p, args.variants)[0] if args.a and args.b else "sequential"
            )
        cfg = options(
            p, args.a, args.b, args.target, args.variants, mode, c.modes(p)
        )
        db.confirm(key, args.fingerprint, cfg, c.bindings)
        return view(key)

    @app.post("/api/{key}/redo/{side}/{attempt}")
    def redo(
        key: str, side: str, attempt: int, paid: bool = False, native: bool = False
    ):
        if c.library and c.library.stats(key)["quarantined"]:
            raise Gate("母本已隔离")
        if db.view(key)["plan"].get("focus"):
            raise Gate("请从原任务重新选择单条成片")
        db.redo(key, side, attempt, paid, native=native)
        return view(key)

    def attempt_for(key, aid):
        r = db.view(key)
        a = next((t for t in r["attempts"] if t["id"] == aid), None)
        if a is None:
            raise Gate("尝试不存在")
        return r, a

    @app.post("/api/{key}/focus/{aid}/{index}")
    def focus(key: str, aid: int, index: int, args: ClipID):
        with locks[key]:
            if c.library and c.library.stats(key)["closed"]:
                raise Gate("原片已进入清理流程，请重新导入素材")
            return view(prepare(c, *attempt_for(key, aid), index, args.model_dump()))

    @app.post("/api/{key}/reconcile/{aid}")
    def reconcile(key: str, aid: int, batch: str = ""):
        with locks[key]:
            return c.reconcile(*attempt_for(key, aid), batch)

    def clip(key, aid, index):
        r, a = attempt_for(key, aid)
        items = a["live"].get("items", [])
        if (
            not 0 <= index < len(items)
            or not items[index]["path"]
            or a["state"] in {"isolated", "unknown"}
        ):
            raise Gate("不可用")
        return r, a, items[index]

    @app.post("/api/{key}/file/{aid}/{index}/mark")
    def mark(key: str, aid: int, index: int, args: Mark):
        with locks[key]:
            _, _, item = clip(key, aid, index)
            if (item["job"] != args.job or item["variant"] != args.variant
                    or item["label"] != args.label
                    or not 0 <= args.ms <= 2**53 - 1 or not 1 <= len(args.text.strip()) <= 500):
                raise Gate("请核对成片和标记内容")
            note = dict(id=aid, job=args.job, variant=args.variant, label=item["label"],
                        ms=args.ms, text=clean(args.text.strip()))
            db.record(key, "review_mark", **note)
            return note

    @app.get("/api/{key}/file/{aid}/{index}")
    def file(key: str, aid: int, index: int):
        with locks[key]:
            r, a, item = clip(key, aid, index)
            p = deliver(db, root, r, a, item)
        return FileResponse(p, filename=p.name, media_type="video/mp4", content_disposition_type="inline")

    @app.post("/api/{key}/export")
    def archive(key: str, attempt: int | None = None, variant: str | None = None):
        with locks[key]:
            return export(c, root, key, attempt, variant)

    @app.get("/")
    def index():
        return FileResponse(ui / "index.html")

    return app
