"""Offline Windows acceptance. Only the SDK children use the isolated interpreter."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace


SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
FAKE = "synthetic-private-signature"


def test_offline_batch_lifecycle(tmp_path, monkeypatch, caplog):
    from tools import maac

    sdk = Path(os.environ.get("MAAC_TEST_SDK_PYTHON", maac.SDK_PYTHON))
    assert sdk.is_absolute() and sdk.is_file(), "isolated regression must supply its SDK without copying host13"
    host = tmp_path / "runtime/host13"
    base = host / "runtime/desk-v1"
    base.mkdir(parents=True)
    media = tmp_path / "media"
    sources = make_sources(media)
    config = base / "mcp-config.json"
    config.write_text(json.dumps(dict(roots=[str(media)])), "utf8")
    port = 65535
    while port > 65533:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    blocked = restrict(monkeypatch, tmp_path, port)
    with published_package(monkeypatch, host) as package, deployment(
            monkeypatch, package, host, port, media) as (c, posts, downloads, web):
        assert web.get("/internal/mcp/catalog").status_code == 403
        peer = base / "control.sqlite3"
        before = peer.read_bytes()
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "PATH"}}
        run = subprocess.run([sdk, "-I", "-B", "-X", "utf8", SCRIPT, "client", host, str(port)],
                             cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf8", timeout=150)
        assert FAKE not in run.stderr + run.stdout + caplog.text
        assert run.returncode == 0, run.stdout + run.stderr
        assert not (tmp_path / "denied").exists()
        for role, count in {"client": 1, "launch": 2, "preflight": 2, "server": 2}.items():
            assert len(list(tmp_path.glob(f"{role}-*.guarded"))) == count
        assert not run.stderr and not blocked and before == peer.read_bytes()
        assert downloads == list(range(1, 16))
        assert [target for side, _, target in posts if side == "b"] == [8, 5, 10]
        spans = [span for side, span, _ in posts if side == "/jobs"]
        assert len(set(spans)) == len(spans) == 10
        assert [span for side, span, _ in posts if side == "/batches"] == [(1, 15), (1, 3)]
        assert all(path.read_bytes() == data for path, data in sources.items())
        # Stop admitting MCP clients. An unresolved receipt must refuse a refresh.
        config.rename(base / "mcp-config.disabled")
        assert not web.app_state.begin_shutdown()
        assert web.get("/").status_code == 200
        assert web.get("/api/services").json()["device"] == "cpu"
        draft = web.post("/api/new", json=dict(title="web", first=1, names=["ep1.mp4"]))
        assert draft.is_success and not c.db.view(draft.json()["id"])["choice"]
        with c.db.tx(False) as db:
            master, = db.execute("""SELECT l.desk_task FROM mcp_links l JOIN mcp_tasks t ON l.task_id=t.id
                WHERE l.kind='master' AND t.state='blocked'""").fetchone()
        assert (c.db.sources / master / "1.media").exists()
    assert not (base / "mcp-endpoint.json").exists()


def make_sources(root):
    from openpyxl import Workbook
    from workbench.tests.test_batch_sheet import ADDRESS, HEADERS

    root.mkdir()
    template = root.parent / "template.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=32x32:d=1", template],
                   check=True, timeout=20)
    for name, indices in [("main", range(1, 16)), ("peer", (1, 2)), ("gap", (1, 3)), ("", (2,))]:
        folder = root / name
        folder.mkdir(exist_ok=True)
        for i in indices:
            (folder / f"ep{i}.mp4").write_bytes(video(root, name, i))
    book = Workbook()
    book.active.append(HEADERS)
    for i in range(15, 0, -1):
        book.active.append(("sheet", i, ADDRESS + str(i)))
    book.save(root / "input.xlsx")
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def video(root, name, i):
    marker = f"{name}-{i}".encode()
    return (root.parent / "template.mp4").read_bytes() + (8 + len(marker)).to_bytes(4, "big") + b"free" + marker


def restrict(mp, tmp_path, port):
    from urllib.parse import urlsplit
    from urllib.request import url2pathname

    blocked = []
    connect = socket.socket.connect
    database = sqlite3.connect

    def local(sock, address):
        # Windows asyncio creates its own temporary loopback socket pair.
        pair = sys._getframe(1).f_code is socket.socketpair.__code__
        if address != ("127.0.0.1", port) and not (pair and address[0] == "127.0.0.1"):
            blocked.append("network")
            raise AssertionError("unexpected destination")
        return connect(sock, address)

    def confined(file, *args, **kwargs):
        path = url2pathname(urlsplit(file).path) if str(file).startswith("file:") else file
        if not Path(path).resolve().is_relative_to(tmp_path):
            blocked.append("database")
            raise AssertionError("non-test database")
        return database(file, *args, **kwargs)

    mp.setattr(socket.socket, "connect", local)
    mp.setattr(sqlite3, "connect", confined)
    return blocked


def gpu_history(home, media):
    from workbench import intake
    from workbench.contracts import normalize, options
    from workbench.delivery import verified
    from workbench.ledger import Ledger
    from workbench.output import output_root
    from workbench.tests.test_batch_outputs import films

    db = Ledger(home)
    draft = intake.draft("web", 1, ["ep1.mp4", "ep2.mp4"])
    key = db.add(draft)
    for i in (1, 2):
        intake.receive(db.sources / key, i, [video(media, "peer", i)])
    plan = intake.publish(db.sources / key, draft)
    db.seal(key, plan)
    choice = options(plan, True, False, 0, [])
    db.confirm(key, plan["fingerprint"], choice, {"a": "gpu-a"})
    attempt, = db.view(key)["latest"]
    db.update(attempt["id"], "active", batch="webjob")
    jobs = [dict(job_id="gpu1", first_episode=1, last_episode=2)]
    films(SimpleNamespace(db=db), dict(desk_task=key, origin=dict(batch="webjob")), jobs)
    raw = dict(batch_id="webjob", pipeline="enhanced-1", editing_strategy="enhanced", total=1,
               first_episode=1, last_episode=2, status="succeeded", jobs=jobs)
    live = normalize("a", "webjob", raw, plan, choice)
    live["history"] = dict(gpu1=dict(usage=usage()))
    db.update(attempt["id"], "done", live=live)
    row = db.view(key)
    verified(db, output_root(home), row, row["latest"][0], live["items"][0])


def usage():
    return dict(api_calls=1, estimated_cost_cny="0.10", unpriced_calls=0)


def highlights(c, batch, plan, choice):
    from workbench.intake import checksum
    from workbench.output import reserve
    from workbench.tests.test_batch_report import price

    home = c.db.root
    folder = home / "highlight/jobs"
    folder.mkdir(parents=True, exist_ok=True)
    items = []
    with sqlite3.connect(folder / "jobs.sqlite3") as db:
        db.execute("CREATE TABLE IF NOT EXISTS episodes(id,batch_id)")
        db.execute("CREATE TABLE IF NOT EXISTS checkpoints(job_id,stage,payload)")
        db.execute("INSERT INTO episodes VALUES(?,?)", (batch, batch))
        for rank in range(1, choice["target"] + 1):
            outputs = {}
            for v in choice["variants"]:
                path = reserve(home, "b", batch, batch, v, rank, lambda _: f"{batch}-{rank}-{v}.mp4")
                path.write_bytes(path.name.encode())
                record = dict(state="ready", path=str(path), size_bytes=path.stat().st_size, sha256=checksum(path))
                if choice["target"] == rank == 5:
                    # Published manifest is intact but the final file was displaced.
                    path.rename(path.with_suffix(".held"))
                db.execute("INSERT INTO checkpoints VALUES(?,?,?)", (batch, f"export/{rank}/{v}", json.dumps(record)))
                outputs[v] = dict(state="ready", download_path=f"/episodes/{batch}/outputs/{rank}/{v}")
            items.append(dict(rank=rank, outputs=outputs))
    return dict(id=batch, job_id=batch, state="completed", first_index=plan["first"],
                highlight_count=choice["target"], variants=choice["variants"], highlights=items,
                sources=[e["name"] for e in plan["episodes"]], **price("0.50", 1))


def engines(c, posts, media):
    import httpx
    from workbench.control import ordered
    from workbench.intake import stamp
    from workbench.tests.test_batch_outputs import films
    from workbench.tests.test_control import ok

    queued, replies, history = {}, {}, []

    def route(req):
        side, path = req.url.host, req.url.path
        if path == "/api/history":
            return httpx.Response(200, json=dict(total=len(history), jobs=history))
        if path == "/api/batches":
            return httpx.Response(200, json=dict(total=0, batches=[]))
        if path in ("/jobs", "/batches") and req.method == "POST":
            with c.db.tx(False) as db:
                aid, key = db.execute("SELECT id,task FROM attempts WHERE state='sending' AND side=?", (side,)).fetchone()
            row = c.db.view(key)
            plan, choice = row["plan"], row["choice"]
            ids = [e["episode_index"] for e in plan["episodes"]]
            assert b'name="force"\r\n\r\nfalse' in req.read()
            assert req.read().count(b'name="files"') == len(ids)
            posts.append(("b" if side == "b" else path, (ids[0], ids[-1]), choice["target"]))
            if plan["title"] == "gap":
                raise httpx.ReadTimeout("lost receipt")
            if plan["title"] == "main" and side == "a":
                until = time.monotonic() + 10
                while not (media.parent / "offline").exists():
                    assert time.monotonic() < until
                    time.sleep(.05)
            batch = f"job{aid}"
            queued[path + "/" + batch] = (batch, key, plan, choice, ids)
            return httpx.Response(202, json=dict(job_id=batch, batch_id=batch, id=batch, total=choice["total"]))
        if path in queued:
            batch, key, plan, choice, ids = queued.pop(path)
            if side == "b":
                replies[path] = highlights(c, batch, plan, choice)
            else:
                meta = dict(pipeline="enhanced-1", editing_strategy="enhanced", status="succeeded")
                if path.startswith("/jobs/"):
                    jobs = [dict(job_id=batch, first_episode=ids[0])]
                    replies[path] = dict(meta, job_id=batch, batch_id=None, bundle_hash=stamp(ordered(plan)),
                                         artifacts=["clip.mp4"])
                else:
                    jobs = [dict(job_id=f"{batch}_{i}_{n}", first_episode=i, last_episode=i+n-1)
                            for n in (2, 3, 4) for i in ids if i+n-1 in ids]
                    replies[path] = dict(meta, batch_id=batch, total=len(jobs), jobs=jobs,
                                         first_episode=ids[0], last_episode=ids[-1])
                films(c, dict(desk_task=key, origin=dict(batch=batch)), jobs)
                history.extend(dict(job_id=j["job_id"], usage=usage()) for j in jobs)
        if path in replies:
            return httpx.Response(200, json=replies[path])
        return ok(req)

    c.clients = {s: httpx.Client(base_url="http://" + s, transport=httpx.MockTransport(route)) for s in "ab"}


@contextmanager
def published_package(mp, host):
    from tools import maac

    package = maac.stage_ui(host)
    mp.syspath_prepend(str(host))

    def loaded():
        return [k for k in sys.modules if k == package or k.startswith(package + ".")]

    # Other stage_ui tests can publish the same digest under a different root.
    for name in loaded():
        mp.delitem(sys.modules, name)
    try:
        yield package
    finally:
        for name in loaded():
            del sys.modules[name]


@contextmanager
def deployment(mp, package, host, port, media):
    from contextlib import nullcontext
    from importlib import import_module
    import msvcrt
    from threading import Thread
    import httpx

    from workbench.tests.test_batch_sheet import ADDRESS
    from workbench.tests.test_hardware import machine

    launch = import_module(package + ".launch")
    assert Path(launch.__file__).parent == host / package
    library = import_module(package + ".library")
    probe = library.Library
    mp.setattr(library, "Library", lambda db: probe(db, edition="offline"))
    mp.setattr(import_module(package + ".hardware"), "sample", machine)
    state = launch.Device(host / "runtime", "v1")
    state.save("cpu")
    gpu_history(state.base, media)
    c = launch.Coordinator(launch.Ledger(state.home("cpu")), {}, dict(a="a", b="b"), lambda *_: None)
    c.device = "cpu"
    (c.db.root / "bindings.json").write_text(json.dumps(c.bindings))
    posts, downloads = [], []
    engines(c, posts, media)

    def remote(address, index, transfer, **kwargs):
        assert address == ADDRESS + str(index)
        downloads.append(index)
        yield video(media, "sheet", index)

    mp.setattr(import_module(package + ".batch_import"), "remote", remote)
    mp.setattr(launch, "services", lambda *a, **kw: nullcontext(c))
    mp.setenv("DASHSCOPE_API_KEY", "synthetic-offline")
    args = SimpleNamespace(port=port, name="v1", check=False, multi=False, library=True, device="cpu")
    servers = []
    factory = launch.uvicorn.Server

    def server(config):
        servers.append(factory(config))
        return servers[-1]

    mp.setattr(launch.uvicorn, "Server", server)
    # A real desk lock + log + loopback listener are all required for reuse.
    runtime = host / "runtime"
    for name in ("python-a/Scripts/python3.exe", "local-reference/source.json"):
        marker = runtime / name
        marker.parent.mkdir(parents=True)
        marker.touch()
    (runtime / "service-test.out").write_text(f"{launch.local(port)}\nControl PID {os.getpid()}\n")
    with (state.base / "desk.lock").open("a+b") as lock, httpx.Client(
            base_url=launch.local(port), trust_env=False, headers={"x-workbench": "1"}) as web:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        worker = Thread(target=launch.run_desk, args=(args, state, "cpu", True, None))
        worker.start()
        try:
            until = time.monotonic() + 15
            while not servers or not servers[0].started:
                assert time.monotonic() < until and worker.is_alive()
                time.sleep(.05)
            web.app_state = servers[0].config.app.state
            yield c, posts, downloads, web
        finally:
            if servers:
                servers[0].should_exit = True
            worker.join(10)
            for client in c.clients.values():
                client.close()
            assert not worker.is_alive()


def launcher(host, port):
    sys.path.insert(0, str(ROOT))
    from tools import maac

    app = maac.Workbench(host)
    assert app.root == Path.cwd() / "runtime/host13"
    assert maac.locked(app.lock) and maac.read_mcp_record(app.home / "mcp-endpoint.json")["port"] == port
    maac.HOST = host
    maac.SDK_PYTHON = Path(sys.executable)
    sys.argv[1:] = ["mcp", "--port", str(port)]

    def guarded_run(cmd, **kwargs):
        # -I ignores PYTHONPATH and sitecustomize. Bootstrap the same guard in
        # both of the SDK subprocesses before running the original entrypoints.
        assert cmd[:5] == [maac.SDK_PYTHON, "-I", "-B", "-X", "utf8"]
        if cmd[5] == "-c":
            guard = f"import runpy; runpy.run_path({str(SCRIPT)!r})['child_guard']('preflight', {port}); "
            return subprocess.run([*cmd[:6], guard + cmd[6]], **kwargs)
        assert cmd[5] == maac.SDK_SCRIPT
        return subprocess.run([*cmd[:5], SCRIPT, "server", host, str(port), *cmd[5:]], **kwargs)

    maac.subprocess = SimpleNamespace(run=guarded_run, DEVNULL=subprocess.DEVNULL,
                                      TimeoutExpired=subprocess.TimeoutExpired)
    # The temporary deployment contains no worker binaries or startup fallback.
    return maac.main()


@asynccontextmanager
async def session(host, port, called):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, cwd=Path.cwd(),
                                   args=["-I", "-B", "-X", "utf8", str(SCRIPT), "launch", str(host), str(port)])
    async with stdio_client(params) as streams, ClientSession(*streams) as sdk:
        await sdk.initialize()
        names = {t.name for t in (await sdk.list_tools()).tools}
        assert len(names) == 19

        async def call(name, **args):
            reply = await sdk.call_tool(name, args)
            body = reply.structuredContent
            assert body and body["ok"] and not reply.isError, (name, body)
            assert FAKE not in str(body)
            called.add(name)
            return body["data"]

        yield call, names


async def report(call, batch):
    revision = 0
    async with asyncio.timeout(40):
        while True:
            status = await call("wait_batch", batch_id=batch, after_revision=revision, timeout_s=5)
            if status["settled"]:
                break
            revision = status["revision"]
    data = await call("get_report", scope=dict(batch_id=batch), detail="series")
    assert data["state"] == status["state"] and data["revision"] == status["revision"]
    path, summary = map(Path, data["paths"])
    assert path.is_relative_to(Path.cwd()) and summary.is_file()
    saved = json.loads(path.read_text("utf8"))
    assert saved["summary"] == data["summary"] and saved["costs"] == data["costs"]
    assert data["summary"]["total"] == 1
    print(batch, data["state"], data["summary"]["verified"], flush=True)
    return saved


async def start(call, plan, key):
    args = dict(plan_id=plan["plan_id"], request_id=key)
    batch = (await call("start_batch", **args))["batch_id"]
    assert (await call("start_batch", **args))["batch_id"] == batch
    return batch


async def client(host, port):
    media = Path.cwd() / "media"
    called = set()
    async with session(host, port, called) as (call, names):
        status = await call("get_system_status")
        assert status["device"] == "cpu" and not status["blockers"], status["blockers"]
        scan = await call("scan_directory", root=str(media))
        assert scan["group_count"] == 2 and scan["issue_count"] == 3
        files = await call("get_manifest", manifest_id=scan["manifest_id"], view="files")
        missing = sorted((f for f in files["items"] if f["status"] == "unresolved"),
                         key=lambda f: f["relative_path"][-5])
        group = dict(title="gap", episodes=[dict(index=i, file_ref=f["file_ref"]) for i, f in enumerate(missing, 1)])
        fixed = await call("validate_manifest", manifest_id=scan["manifest_id"], groups=[group])
        assert fixed["group_count"] == 3 and not fixed["issue_count"]
        ref = fixed["manifest_id"]
        ids = {g["title"]: g["series_id"] for g in fixed["summary"]["groups"]}
        main = dict(manifest_id=ref, series_ids=[ids["main"]])
        defaults = dict(mix=dict(mode="all"), highlights=dict(target=dict(mode="half")))
        plan = await call("preview_batch", **main, defaults=defaults)
        options = plan["items"][0]["options"]
        assert options["mix"]["max_files"] == 39
        assert options["highlights"]["per_variant"] == dict(highlight=8, prefixed=8)
        args = dict(plan_id=plan["plan_id"], request_id="directory")
        batch = (await call("start_batch", **args))["batch_id"]

    # Only after EOF can the first native submission return. Wait for publication
    # with no SDK client connected, then locate the same batch by request key.
    (media.parent / "offline").touch()
    async with asyncio.timeout(30):
        while not list((media.parent / "output/reports" / batch).glob("*/report.json")):
            await asyncio.sleep(.1)

    async with session(host, port, called) as (call, names):
        found, = (await call("list_batches", request_id="directory"))["items"]
        assert found["batch_id"] == batch and found["settled"]
        assert (await call("start_batch", **args))["batch_id"] == batch
        all_report = await report(call, batch)
        assert all_report["state"] == "completed"
        assert {v: d["verified"] for v, d in all_report["series"][0]["variants"].items()} == {
            "mix": 39, "highlight": 8, "prefixed": 8}
        assert all_report["summary"]["verified"] == 55 and all_report["costs"]["calls"] == 40
        assert all_report["costs"]["estimated_cny"] == "4.40"
        meters = {m["meter_ref"] for m in all_report["meters"]}
        assert len(meters) == 40 and meters == {o["meter_ref"] for o in all_report["series"][0]["operations"]}
        selection = dict(mix=dict(mode="select_n", count=10), highlights=dict(variants=[]))
        plan = await call("preview_batch", **main, defaults=selection)
        assert plan["items"][0]["options"]["mix"]["max_files"] == 39
        selected = await start(call, plan, "selection")
        picks = await report(call, selected)
        assert picks["summary"]["reused"] == 39 and picks["summary"]["selected"] == 10
        assert picks["costs"]["calls"] == 0 and picks["historical_costs"]["calls"] == 39
        outputs = await call("list_outputs", scope=dict(batch_id=selected), selected_only=True)
        assert len(outputs["items"]) == 10 and all(Path(f["path"]).is_file() for f in outputs["items"])
        task, = (await call("list_tasks", batch_id=selected))["items"]
        ranked = await call("recommend_outputs", task_id=task["task_id"], variant="mix", count=10)
        assert not ranked["shortfall"]

        workbook = media / "input.xlsx"
        limit = dict(mix=dict(mode="produce_n", count=10), highlights=dict(variants=[]))

        async def preview_sheet():
            sheet = await call("parse_sheet", path=str(workbook))
            plan = await call("preview_batch", manifest_id=sheet["manifest_id"], defaults=limit)
            assert plan["items"][0]["options"]["mix"]["max_files"] == 10
            return plan

        async def reject_stale(plan, key):
            stale = await report(call, await start(call, plan, key))
            assert stale["state"] == "failed" and not stale["series"][0]["operations"]
            assert [i["code"] for i in stale["issues"]] == ["SOURCE_CHANGED"]
            assert stale["costs"]["calls"] == 0

        plan = await preview_sheet()
        original = workbook.rename(workbook.with_suffix(".saved"))
        try:
            workbook.write_bytes(original.read_bytes())  # same content, new file identity
            await reject_stale(plan, "replaced-sheet")
        finally:
            original.replace(workbook)
        plan = await preview_sheet()
        data, info = workbook.read_bytes(), workbook.stat()
        try:
            # Change a ZIP local-header timestamp in place. Only a content
            # reread can catch this with identity, size and mtime preserved.
            workbook.write_bytes(data[:10] + bytes([data[10] ^ 1]) + data[11:])
            os.utime(workbook, ns=(info.st_atime_ns, info.st_mtime_ns))
            assert os.path.samestat(info, workbook.stat()) and info.st_mtime_ns == workbook.stat().st_mtime_ns
            await reject_stale(plan, "modified-sheet")
        finally:
            workbook.write_bytes(data)
        ten = await report(call, await start(call, await preview_sheet(), "sheet"))
        assert ten["summary"]["verified"] == ten["costs"]["calls"] == 10

        single = await call("import_series", manifest_id=ref, series_id=ids["peer"], request_id="import")
        ready = await report(call, single["batch_id"])
        assert ready["state"] == "ready" and not ready["costs"]["calls"]
        task = await call("get_task", task_id=single["task_id"])
        mixing = dict(highlights=dict(variants=[]))
        result = await call("start_series", task_id=task["task_id"], fingerprint=task["fingerprint"],
                            request_id="produce", options=mixing)
        assert result["batch_id"] == single["batch_id"]
        cross = await report(call, result["batch_id"])
        assert cross["revision"] > ready["revision"] and cross["summary"]["reused"] == 1
        assert cross["costs"]["calls"] == 0 and cross["historical_costs"]["calls"] == 1
        source, = cross["series"][0]["files"]
        assert source["device"] == "gpu" and source["source"] == "web" and Path(source["path"]).is_file()
        path = Path(source["path"])
        assert path.is_relative_to(media.parent / "output")
        displaced = path.rename(path.with_suffix(".held"))
        plan = await call("preview_batch", manifest_id=ref, series_ids=[ids["peer"]], defaults=mixing)
        conflict = await report(call, await start(call, plan, "conflict"))
        assert conflict["summary"]["skipped"] == 1 and conflict["summary"]["verified"] == 0
        assert conflict["series"][0]["operations"][0]["reason"] == "HISTORY_CONFLICT"
        displaced.rename(path)

        reports = []
        for key, count in [("five", 5), ("ten", 10), ("ten-again", 10)]:
            high = dict(variants=["highlight"], target=dict(mode="fixed", count=count))
            plan = await call("preview_batch", **main, defaults=dict(mix=dict(mode="off"), highlights=high))
            r = await report(call, await start(call, plan, key))
            if count == 5:
                assert r["state"] == "partial" and r["summary"]["verified"] == 4
                issue, = (await call("list_issues", batch_id=r["batch_id"]))["items"]
                assert issue["code"] == "DELIVERY_MISSING" and issue["actions"] == ["recheck_delivery"]
                held, = (media.parent / "output").rglob("*.held")
                held.rename(held.with_suffix(".mp4"))
                await call("recover_issue", issue_id=issue["issue_id"], expected_revision=issue["revision"],
                           action="recheck_delivery", request_id="recheck")
                recovered = await report(call, r["batch_id"])
                assert recovered["revision"] > r["revision"] and Path(r["paths"][0]).is_file()
                r = recovered
            assert r["summary"]["verified"] == count
            reports.append(r)
        assert len({r["batch_id"] for r in reports}) == 3
        assert [r["costs"]["calls"] for r in reports] == [1, 1, 0]
        assert reports[2]["summary"]["reused"] == 10
        assert reports[2]["meters"][0]["meter_ref"] == reports[1]["meters"][0]["meter_ref"]

        plan = await call("preview_batch", manifest_id=ref, series_ids=[ids["gap"]], defaults=mixing,
                          retry_policy=dict(reconcile_retries=0))
        lost = await start(call, plan, "lost")
        pending = await report(call, lost)
        assert not pending["final"] and pending["state"] == "blocked"
        assert pending["costs"]["estimated_cny"] is None and pending["costs"]["partial"]
        assert (await call("get_batch", batch_id=lost))["summary"]["blocked"] == 1
        issues = (await call("list_issues", batch_id=lost))["items"]
        assert issues and all(i["code"] == "SUBMISSION_UNKNOWN" and not i["actions"] for i in issues)
        assert called == names


def child_guard(mode, port):
    from asyncio.windows_events import IocpProactor
    from uuid import uuid4

    probing = True

    def audit(event, args):
        if event in ("socket.connect", "socket.sendto", "socket.bind"):
            address = args[1]
            if sys._getframe(1).f_code is socket.socketpair.__code__ and address[0] == "127.0.0.1":
                return  # asyncio's private Windows socket pair
        elif event == "socket.getaddrinfo":
            address = args[:2]
        elif event in ("socket.gethostbyname", "socket.gethostbyaddr", "sqlite3.connect"):
            address = None  # no DNS or databases in the SDK/launcher
        else:
            return
        if address != ("127.0.0.1", port):
            if not probing:
                Path("denied").touch()
            raise PermissionError("outside the test endpoint")

    # Windows asyncio ConnectEx bypasses socket.socket.connect.
    connect = IocpProactor.connect

    def local(self, conn, address):
        sys.audit("socket.connect", conn, address)
        return connect(self, conn, address)

    sys.addaudithook(audit)
    IocpProactor.connect = local
    # Simulate forbidden audit events. Never attempt to contact these addresses.
    for endpoint in (("127.0.0.1", port + 1), ("192.0.2.1", port)):
        try:
            IocpProactor.connect(None, None, endpoint)
        except PermissionError:
            continue
        raise AssertionError(f"{mode} missing network guard")
    probing = False
    Path(f"{mode}-{uuid4()}.guarded").touch()


if __name__ == "__main__":
    mode, root, number, *args = sys.argv[1:]
    assert Path(root) == Path.cwd() / "runtime/host13"
    child_guard(mode, int(number))
    if mode == "server":
        import runpy

        if Path(args[0]) != ROOT / "tools/mcp_stdio.py":
            raise AssertionError("unexpected SDK script")
        sys.argv = args
        runpy.run_path(args[0], run_name="__main__")
        raise SystemExit(0)
    if mode == "launch":
        raise SystemExit(launcher(Path(root), int(number)))
    assert mode == "client"
    asyncio.run(client(Path(root), int(number)))
