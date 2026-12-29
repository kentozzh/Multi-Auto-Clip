"""Single coordinator. One native intake per branch attempt, query-only after a lost response."""

import logging
import time
import subprocess
from contextlib import ExitStack
from datetime import datetime

import httpx

from . import focus
from .contracts import TERMINAL, VARIANTS, check, eligible, fields, identifier, normalize, numbers
from .intake import Gate, checksum, stamp
from .resources import outstanding
from .transfer import distribute

IDLE = {"waiting", "delayed", "resource", "blocked"}
BUSY = {"active", "sending", "unknown", "isolated"}
WAITING_FOR_BATCH = "等待在途批次结束或对账"
ACCOUNT_BLOCKED = "密钥或额度不可用，暂停新分发"
ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, OSError)


def ordered(plan):
    return [
        (e["episode_index"], e["episode_id"], e["sha256"]) for e in plan["episodes"]
    ]


def signatures(plan, choice):
    return {
        "bundle": stamp(ordered(plan)),
        "names": [e["name"] for e in plan["episodes"]],
        "hashes": [e["sha256"] for e in plan["episodes"]],
        "first": plan["first"],
        "variants": choice["variants"],
        "target": choice["target"],
    }


def history(client, jobs, *, creation=False):
    wanted = {j["job"] for j in jobs}
    offset = 0
    entries = {}
    while wanted:
        data = (
            client.get("/api/history", params={"limit": 100, "offset": offset})
            .raise_for_status()
            .json()
        )
        for j in data["jobs"]:
            if j["job_id"] in wanted:
                if creation:
                    return j["created_at"]
                entries[j["job_id"]] = {
                    k: numbers(j.get(k)) for k in ("usage", "calls", "stages")
                }
                wanted.remove(j["job_id"])
        offset += len(data["jobs"])
        if not data["jobs"] or offset >= data["total"]:
            break
    return None if creation else entries


class Coordinator:
    def __init__(self, db, clients, bindings, admit):
        self.db = db
        self.clients = clients
        self.bindings = bindings
        self.historical_bindings = []
        self.admit = admit
        self.modes = lambda plan: ()
        self.default_mode = "sequential"
        self.device = "gpu"
        self.switchable = False
        self.next_device = None
        self.stagger_timeout = 900
        self.library = None
        self.multi = False
        self.relay = False
        self.quota = None
        self.account_blocked = False
        if db:
            with db.tx(False) as con:
                last = con.execute("""SELECT json_extract(details,'$.blocked') FROM events
                    WHERE type='account_gate' ORDER BY rowid DESC LIMIT 1""").fetchone()
                self.account_blocked = bool(last and last[0])
        self.review = {"a": [], "b": []}
        self.last_grant = None
        self.next = {}
        self.delay = {}

    def enable_staggered(self, *, default=True, relay=False):
        self.relay = relay
        self.stagger_timeout = None
        self.default_mode = ("relay" if relay else "staggered") if default else "sequential"
        modes = ("staggered", "relay") if relay else ("staggered",)
        self.modes = lambda p: modes if not p.get("focus") and len(p["episodes"]) >= 2 else ()

    def schedules(self, plan, variants=VARIANTS):
        modes = ["sequential", *self.modes(plan)]
        if "relay" in modes and set(variants) != VARIANTS:
            modes.remove("relay")
        # Two episodes yield only one combination, so there is nothing to overlap.
        if self.default_mode != "sequential" and len(plan["episodes"]) > 2:
            modes.sort(key=lambda mode: (mode != self.default_mode, mode != "staggered"))
        return modes

    def client(self, side, binding, submit=False):
        c = self.clients[side]
        status = c.get("/internal/ready").raise_for_status().json()
        if submit and (status.get("key_valid") is False or status.get("quota_available") is False):
            raise Gate(ACCOUNT_BLOCKED)
        if (
            binding != self.bindings[side]
            or status["binding"] != binding
            or status.get("review", []) != self.review[side]
            or not status["ready"]
        ):
            raise Gate("实例、版本或 worker 不可用")
        if submit and side == "a":
            opts = c.get("/api/editing-strategies").raise_for_status().json()["options"]
            if not any(
                r["value"] == "enhanced"
                and r["pipeline"] == "enhanced-1"
                and r["available"]
                for r in opts
            ):
                raise Gate("增强策略 enhanced-1 不可用")
        return c

    def account_gate(self, blocked):
        if self.account_blocked != blocked:
            if self.db:
                self.db.record(None, "account_gate", blocked=blocked)
            self.account_blocked = blocked

    def can_replace_blocked_key(self):
        """Allow a same-device restart only for account-blocked queues and their unsent siblings."""
        if not self.account_blocked or not self.db:
            return False
        with self.db.tx(False) as con:
            if con.execute("SELECT 1 FROM mcp_tasks WHERE state IN ('queued','importing')").fetchone():
                return False
            rows = con.execute("""SELECT coalesce(l.task_id,a.task) owner,a.state,a.why,a.batch,a.sent
                FROM attempts a LEFT JOIN mcp_links l ON l.desk_task=a.task
                WHERE a.state NOT IN ('done','cancelled','rejected')
                  AND a.attempt=(SELECT max(attempt) FROM attempts WHERE task=a.task AND side=a.side)
                """).fetchall()
        blocked = set()
        for owner, state, why, batch, sent in rows:
            if batch is not None or sent is not None:
                return False
            if state == "blocked" and why == ACCOUNT_BLOCKED:
                blocked.add(owner)
            elif state not in ("waiting", "delayed"):
                return False
        return bool(blocked) and all(row["owner"] in blocked for row in rows)

    def check_submission(self):
        if self.account_blocked:
            raise Gate(ACCOUNT_BLOCKED)
        if (self.multi and not self.quota) or (self.quota and not self.quota.healthy()):
            raise Gate("配额通道异常，暂停新分发")

    def send(self, row, a, reservations=(), *, paused_peer=False):
        side, aid = a["side"], a["id"]
        plan, choice = row["plan"], row["choice"]
        single = plan.get("focus")
        combo = plan.get("combo")
        source = row["id"]
        try:
            if plan.get("managed"):
                from .batch_dispatch import source_key
                source = source_key(self, row, a)
            if combo:
                check(not single and side == "a" and choice["sides"] == ["a"]
                      and choice["mode"] == "sequential" and choice["max_files"] == choice["total"] == 1
                      and a["action"] == "submit" and stamp(plan["episodes"]) == plan["fingerprint"]
                      and stamp(ordered(plan)) == combo["bundle_hash"] and 2 <= len(plan["episodes"]) <= 4
                      and [e["episode_index"] for e in plan["episodes"]]
                      == list(range(combo["first"], combo["last"]+1)))
            if single:
                check(single["binding"] == a["binding"] and single["side"] == side
                      and choice["sides"] == [side] and choice["max_files"] == 1
                      and a["action"] == ("submit" if side == "a" else "local_render")
                      and stamp(plan["episodes"]) == plan["fingerprint"])
            self.check_submission()
            if self.library and self.library.stats(source)["quarantined"]:
                raise Gate("母本已隔离，停止新分发")
            if choice["mode"] != "sequential" and choice["mode"] not in self.modes(
                plan
            ):
                raise Gate("并行配置未通过当前实例和素材核验")
            client = self.client(side, a["binding"], True)
            # A starts alone. B also runs alone if A finished while it waited.
            capacity = outstanding(row) if plan.get("managed") or (self.relay and not reservations) else choice
            if choice["mode"] in ("staggered", "relay") and not reservations and not any(
                other["side"] != side and other["state"] in BUSY | {"paused"}
                for other in row["latest"]
            ):
                capacity = dict(capacity, mode="sequential")
            wait = (
                self.admit(
                    side,
                    plan,
                    capacity,
                    reservations=reservations,
                    paused_peer=paused_peer,
                )
                if reservations or paused_peer
                else self.admit(side, plan, capacity)
            )
            if hasattr(self.admit, "last"):
                self.db.record(
                    row["id"],
                    "admission",
                    id=aid,
                    side=side,
                    mode=choice["mode"],
                    reason=wait,
                    resources=self.admit.last,
                )
            if wait:
                self.db.update(aid, "resource", why=wait, expect=a["state"])
                return
            folder = self.db.sources / source
            if plan.get("managed"):
                check(folder.resolve() == folder.absolute())
            for e in plan["episodes"]:
                p = folder / f"{e['episode_index']}.media"
                if self.library:
                    self.library.ensure(source, p, e["size"], e["sha256"])
                elif p.is_symlink() or checksum(p) != e["sha256"]:
                    raise Gate("母本内容变化，分发已停止")
        except ERRORS as exc:
            self.db.update(
                aid,
                "blocked",
                why=str(exc) if isinstance(exc, Gate) else "服务或母本暂不可用",
                expect=a["state"],
            )
            return
        if not self.db.claim(aid):
            return
        if single and side == "b":
            try:
                job, live = focus.render(self.db, row)
            except (*ERRORS, subprocess.SubprocessError) as exc:
                self.db.update(aid, "rejected", expect="sending",
                               why=str(exc) if isinstance(exc, Gate) else "本地渲染失败，原成片已保留")
            else:
                self.db.update(aid, "done", batch=job, live=live, expect="sending")
            return
        retry = a["action"] == "retry"
        try:
            if retry:
                old = next(
                    t
                    for t in row["attempts"]
                    if t["side"] == side and t["attempt"] == a["attempt"] - 1
                )
                batch = identifier(old["batch"])
                r = client.post(f"/batches/{batch}/retry")
            else:
                with ExitStack() as stack:
                    files = [
                        (
                            "files",
                            (
                                e["name"],
                                stack.enter_context(
                                    (folder / f"{e['episode_index']}.media").open("rb")
                                ),
                                "video/mp4",
                            ),
                        )
                        for e in plan["episodes"]
                    ]
                    r = distribute(
                        client,
                        self.db,
                        row["id"],
                        side,
                        files,
                        fields(side, plan, choice, bool(single) or a["action"] == "force"),
                        endpoint="/jobs" if single or combo else "/batches",
                    )
            if r.status_code in (401, 402, 403, 429):
                self.account_gate(True)
            if r.status_code in (400, 404, 409, 413, 422, 507):
                self.db.update(
                    aid, "rejected", why=f"HTTP {r.status_code}", expect="sending"
                )
                return
            if retry:
                if r.status_code != 202 or r.json().get("queued") is not True:
                    if r.status_code == 202 and r.json().get("queued") is False:
                        self.db.update(
                            aid, "rejected", why="未重新排队", expect="sending"
                        )
                        return
                    raise Gate("回执不明")
            else:
                if r.status_code != 202:
                    raise Gate("回执不明")
                batch = identifier(r.json()["job_id" if single or combo else "batch_id"])
            self.db.update(aid, "active", batch=batch, expect="sending")
            if not retry and not single and not combo:
                if (side == "a" and r.json().get("total") != choice["total"]) or (
                    side == "b" and r.json().get("id") != batch
                ):
                    self.db.update(aid, "isolated", why="原生回执不符", expect="active")
                self.db.record(
                    row["id"],
                    "local_distribution",
                    side=side,
                    bytes=plan["bytes"],
                    attempt=a["attempt"],
                )
        except ERRORS:
            self.db.update(
                aid, "unknown", why="提交回执未知，禁止自动重发", expect="sending"
            )

    def inspect(self, row, a, batch):
        identifier(batch)
        managed = row["plan"].get("managed")
        if managed:
            check(not a["batch"] or a["batch"] == batch)
            if a["state"] in ("unknown", "isolated"):
                from .batch_dispatch import source_key
                source_key(self, row, a)
            with self.db.tx(False) as con:
                check(not con.execute("""SELECT 1 FROM attempts
                    WHERE side=? AND batch=? AND task<>?""", (a["side"], batch, row["id"])).fetchone())
        single = row["plan"].get("focus")
        if single and a["side"] == "b":
            item, = a["live"]["items"]
            check(item["job"] == batch and item["local_sha256"] ==
                  checksum(focus.local_path(self.db.root, batch)))
            return "done", a["live"]
        binding = a["binding"]
        if (a["state"] == "done" and a["batch"] == batch
                and row.get("bindings") in self.historical_bindings
                and row["bindings"][a["side"]] == binding):
            # Read-only inspection of a known terminal batch. Submission and
            # retry still require the exact original worker identity.
            binding = self.bindings[a["side"]]
        c = self.client(a["side"], binding)
        if single or row["plan"].get("combo"):
            reply = c.get("/jobs/" + batch).raise_for_status().json()
            raw = focus.single_job(reply, batch, row["plan"], stamp(ordered(row["plan"])))
        else:
            raw = c.get("/batches/" + batch).raise_for_status().json()
            receipt = c.post(
                "/internal/check/" + batch, json=signatures(row["plan"], row["choice"])
            ).raise_for_status().json()
            check(receipt["match"] is True)
        if managed and not a["batch"]:
            # The authenticated desk is the sole submitter. Never adopt pre-existing
            # identical material or a job whose creation time cannot be proven.
            created = raw.get("created_at")
            if row["plan"].get("combo"):
                created = reply.get("created_at") or history(c, [{"job": batch}], creation=True)
            check(isinstance(created, str) and a["sent"] is not None)
            try:
                moment = datetime.fromisoformat(created)
            except ValueError:
                raise Gate("无法核实原作业时间") from None
            check(moment.tzinfo and a["sent"] <= moment.timestamp() <= time.time())
        live = normalize(a["side"], batch, raw, row["plan"], row["choice"])
        state = live["native"]
        if state in TERMINAL[a["side"]]:
            if a["side"] == "a":
                try:
                    live["history"] = history(c, live["items"])
                except ERRORS:
                    live["history_pending"] = True
            return "done", live
        return ("paused" if state == "paused" else "active"), live

    def _check_account_error(self, live):
        reasons = [live.get("reason"), *[item.get("reason") for item in live.get("items", [])]]
        if any(reason == f"{prefix} HTTP {status}" for reason in reasons
               for prefix in ("Provider", "Model service returned") for status in (401, 402, 403, 429)):
            self.account_gate(True)

    def poll(self, row, a, now):
        aid = a["id"]
        try:
            state, live = self.inspect(row, a, a["batch"])
            self._check_account_error(live)
            self.db.update(aid, state, live=live, expect=a["state"])
            self.delay[aid] = 3
            self.next[aid] = now + (30 if state == "paused" else 3)
        except Gate as exc:
            self.db.update(aid, "isolated", why=str(exc), expect=a["state"])
        except ERRORS as exc:
            if row["plan"].get("managed") and (isinstance(exc, (KeyError, TypeError))
                    or isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404):
                self.db.update(aid, "isolated", why="无法核实原生作业", expect=a["state"])
                return
            self.delay[aid] = min(30, 2 * self.delay.get(aid, 3))
            self.next[aid] = now + self.delay[aid]
            self.db.update(
                aid, a["state"], why="状态查询失败，保留上次进度", expect=a["state"]
            )

    def reconcile(self, row, a, batch=None, *, auto=False):
        managed = row["plan"].get("managed")
        if a["state"] != "unknown" and not (managed and a["state"] == "isolated"):
            raise Gate("无需对账")
        if not batch:
            matches = self._matches(row, a)
            if not (managed and auto and len(matches) == 1):
                return matches
            batch = matches[0]
        elif managed and not a["batch"] and not row["plan"].get("combo"):
            # A supplied batch ID is a selection, not proof of ownership.
            check(self._matches(row, a) == [batch])
        state, live = self.inspect(row, a, batch)
        self._check_account_error(live)
        check(self.db.update(a["id"], state, batch=batch, live=live, expect=a["state"]))
        return [batch]

    def _matches(self, row, a):
        managed = row["plan"].get("managed")
        c = self.client(a["side"], a["binding"])
        if managed and a["batch"]:
            return [a["batch"]]
        if row["plan"].get("focus") or row["plan"].get("combo"):
            return []
        matches = []
        offset = 0
        while True:
            page = (
                c.get("/api/batches", params={"limit": 100, "offset": offset})
                .raise_for_status()
                .json()
            )
            for item in page["batches"]:
                candidate = identifier(item["batch_id"])
                try:
                    self.inspect(row, a, candidate)
                except Gate:
                    continue
                matches.append(candidate)
            offset += len(page["batches"])
            if managed and (offset > page["total"] or (not page["batches"] and offset < page["total"])):
                return []
            if not page["batches"] or offset >= page["total"]:
                break
        return matches

    def _handoff(self, queue, busy, now):
        """Only the next confirmed full order may use a newly vacant engine."""
        if not self.relay or self.multi or len(busy) != 1 or len(queue) < 2:
            return None
        first, second = list(queue)[:2]
        if first not in busy or any(queue[k][0]["mode"] != "relay" for k in (first, second)):
            return None
        if any(a["state"] == "paused" for rows in queue.values() for a in rows):
            return None
        # schedule() omits completed sides. The first series must have one
        # healthy active side left and the next must be entirely unstarted.
        if len(queue[first]) != 1 or queue[first][0]["state"] != "active" or queue[first][0]["why"]:
            return None
        if len(queue[second]) != 2 or any(
            a["state"] not in ("waiting", "delayed", "resource") for a in queue[second]
        ):
            return None
        free = "b" if queue[first][0]["side"] == "a" else "a"
        if not any(a["side"] == free and now >= self.next.get(a["id"], 0) for a in queue[second]):
            return None
        prior = self.db.view(first)
        by_side = {a["side"]: a for a in prior["latest"]}
        if (set(by_side) != {"a", "b"} or by_side[free]["state"] != "done"
                or not any(a["state"] == "active" and not a["why"] for a in prior["latest"])
                or not by_side["a"]["live"].get("ready") or not by_side[free]["live"].get("ready")
                or any(a["attempt"] != 1 or a["why"] or a["live"].get("errors")
                       or a["live"].get("native") in ("partial", "failed")
                       for a in prior["latest"])):
            return None
        return second, free, prior

    def step(self, now):
        busy = set()
        occupied = {}
        uncertain = False
        queue = self.db.schedule()
        polled = False
        for key, rows in queue.items():
            if not any(a["state"] in ("active", "paused") and now >= self.next.get(a["id"], 0)
                       for a in rows):
                continue
            r = self.db.view(key)
            for a in r["latest"]:
                if a["state"] in ("active", "paused") and now >= self.next.get(
                    a["id"], 0
                ):
                    self.poll(r, a, now)
                    polled = True
        # A completed or isolated side changes admission in this same tick.
        if polled:
            queue = self.db.schedule()
        for key, rows in queue.items():
            for attempt in rows:
                if attempt["state"] in BUSY or (
                    attempt["state"] == "paused" and (self.multi or attempt["mode"] == "relay")
                ):
                    busy.add(key)
                    occupied.setdefault(key, set()).add(attempt["side"])
                    uncertain |= attempt["state"] not in ("active", "paused")
        keys = list(queue)
        handoff = None if uncertain else self._handoff(queue, busy, now)
        if self.multi and self.last_grant in keys:
            pos = keys.index(self.last_grant) + 1
            keys = keys[pos:] + keys[:pos]
        for key in keys:
            if not any(a["state"] in IDLE and now >= self.next.get(a["id"], 0)
                       for a in queue[key]):
                continue
            if not self.multi and busy - {key}:
                for a in queue[key]:
                    if handoff and (key, a["side"]) == handoff[:2]:
                        r = self.db.view(key)
                        target = next((item for item in r["latest"] if item["id"] == a["id"]), None)
                        prior = handoff[2]
                        if target and all(item["attempt"] == 1 and item["state"] in
                                          ("waiting", "delayed", "resource") for item in r["latest"]):
                            self.send(r, target, [(prior["plan"], outstanding(prior))])
                            if any(item["id"] == a["id"] and item["state"] in IDLE
                                   for item in self.db.view(key)["latest"]):
                                self.next[a["id"]] = now + 15
                        continue
                    if (a["state"] in IDLE and now >= self.next.get(a["id"], 0)
                            and (a["state"] != "delayed" or a["why"] != WAITING_FOR_BATCH)):
                        self.db.update(a["id"], "delayed", why=WAITING_FOR_BATCH, expect=a["state"])
                continue
            r = self.db.view(key)
            previous = None
            for a in r["latest"]:
                if a["state"] in IDLE and now >= self.next.get(a["id"], 0):
                    others = busy - {key}
                    paused_peer = self.multi and any(
                        peer["state"] == "paused" and peer["side"] != a["side"]
                        for peer in r["latest"]
                    )
                    cross = (
                        self.multi
                        and not uncertain
                        and len(others) == 1
                        and key not in busy
                        and r["choice"]["mode"] == "sequential"
                        and all(a["side"] not in occupied[k] for k in others)
                    )
                    if (
                        (others and not cross)
                        or (uncertain and (self.multi or key in busy))
                        or (
                            a["side"] == "b"
                            and not eligible(
                                r["choice"]["mode"], previous, now, self.stagger_timeout
                            )
                        )
                        or (
                            key in busy
                            and r["choice"]["mode"] == "sequential"
                            and not paused_peer
                        )
                    ):
                        why = (
                            ("等待混剪首片" if self.stagger_timeout is None else "等待首片或错峰上限")
                            if a["side"] == "b"
                            and r["choice"]["mode"] in ("staggered", "relay")
                            and not uncertain and not others
                            else WAITING_FOR_BATCH
                        )
                        if a["state"] != "delayed" or a["why"] != why:
                            self.db.update(a["id"], "delayed", why=why, expect=a["state"])
                    else:
                        reservations = []
                        if cross:
                            for other in others:
                                task = self.db.view(other)
                                reservations.append((task["plan"], outstanding(task)))
                        self.send(r, a, reservations, paused_peer=paused_peer)
                        new = next(
                            v for v in self.db.view(key)["latest"] if v["id"] == a["id"]
                        )
                        if new["state"] in BUSY:
                            busy.add(key)
                            occupied.setdefault(key, set()).add(a["side"])
                            uncertain |= new["state"] != "active"
                            self.last_grant = key
                        if new["state"] in IDLE:
                            self.next[a["id"]] = now + 15
                        a = new
                if a["side"] == "a":
                    previous = a

    def serve(self, stop):
        self.db.recover()
        while not stop.is_set():
            try:
                self.step(time.time())
            except Exception as err:  # noqa: BLE001 -- keep monitoring, never retry an uncertain submission
                logging.getLogger(__name__).error(
                    "Control failure %s", type(err).__name__
                )
                self.db.recover()
            stop.wait(1)
