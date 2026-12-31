"""Read native delivery receipts across devices. Only the active desk caches summaries."""

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from .audit import native_info
from .contracts import VARIANTS, check, identifier
from .delivery import identity
from .intake import checksum, stamp
from .output import directory, output_root
from .progress import metrics
from .prefix import OPENING_MS

_RULE = {"mix": "enhanced-1", "highlights": "highlights-1"}
_SIDE = {"mix": "a", "highlights": "b"}
_INVALID = (AttributeError, KeyError, TypeError, ValueError, IndexError, OSError, RuntimeError, OverflowError)


def _episodes(plan):
    rows = plan["episodes"]
    check(stamp(rows) == plan["fingerprint"] and 1 <= len(rows) <= 200)
    result = {}
    for index, row in enumerate(rows, plan["first"]):
        check(row["episode_index"] == index and re.fullmatch("[0-9a-f]{64}", row["sha256"]))
        result[index] = row["sha256"]
    return result


def _span(episodes, unit):
    return [[i, episodes[i]] for i in range(unit["first"], unit["last"] + 1)]


def work_key(plan: dict, unit: dict, binding: str) -> str:
    kind = unit["kind"]
    span = _span(_episodes(plan), unit)
    check(2 <= len(span) <= 4 if kind == "mix" else bool(span))
    versions = sorted(unit["variants"]) if kind == "highlights" else []
    return stamp([binding, kind, unit.get("rule_version", _RULE[kind]), span,
                  unit["target"] if versions else None, versions])


def claim_history(plan: dict, unit: dict) -> dict:
    """Store on an unresolved T10 producer so the peer can see it before dispatch."""
    kind = unit["kind"]
    return dict(kind=kind, span=_span(_episodes(plan), unit),
                binding=plan["bindings"][_SIDE[kind]], rule_version=unit.get("rule_version", _RULE[kind]),
                target=unit.get("target"), variants=unit.get("variants", []))


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _claims(con, tables):
    if "mcp_operations" in tables:
        yield from con.execute("""SELECT id, task_id, state, revision, payload FROM mcp_operations
            WHERE kind IN ('mix','highlights') AND owner_id IS NULL AND work_key IS NOT NULL""")


def history_version(con):
    """Comparable within an already open transaction, including T10's unsubmitted claims."""
    tables = _tables(con)
    queries = ["SELECT id,plan,choice,bindings,sealed FROM series WHERE choice IS NOT NULL",
               "SELECT id,task,side,binding,state,batch,live,finished FROM attempts",
               "SELECT * FROM files", "SELECT * FROM output_names"]
    if "mcp_links" in tables:
        queries.append("SELECT task_id,desk_task FROM mcp_links")
    return stamp([[stamp(tuple(row)) for row in con.execute(sql)] for sql in queries]
                 + [[stamp(tuple(row)) for row in _claims(con, tables)]])


def unchanged(con, homes, current, versions):
    """Call before reserving, inside the current ledger's write transaction."""
    try:
        for device, home in homes.items():
            if device == current:
                version = history_version(con)
            else:
                path = home / "control.sqlite3"
                try:
                    path.stat()
                except FileNotFoundError:
                    version = None
                else:
                    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as peer:
                        peer.execute("BEGIN")
                        version = history_version(peer)
            if version != versions[device]:
                return False
        return True
    except (sqlite3.Error, *_INVALID):
        return False


def _read(home, device, cache, names, archives):
    path = home / "control.sqlite3"
    try:
        path.stat()
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return [], [], None
    check(path.resolve() == path.absolute())
    root = output_root(home)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        tables = _tables(con)
        links = defaultdict(list)
        if "mcp_links" in tables:
            for task, desk in con.execute("SELECT task_id,desk_task FROM mcp_links"):
                links[desk].append(task)
        for side, job, variant, rank, name in con.execute("SELECT * FROM output_names"):
            owner = (device, side, job, variant, rank)
            names[root / name].add(owner)
            names[owner].add(root / name)
        files = defaultdict(list)
        for aid, address, archive, size, digest in con.execute("SELECT * FROM files"):
            files[aid, address].append((archive, size, digest))
        attempts = []
        for row in con.execute("""SELECT a.*, s.plan,s.sealed,s.choice,s.bindings,
                coalesce(json_extract(p.plan,'$.title'),json_extract(s.plan,'$.title')) title
                FROM attempts a JOIN series s ON s.id=a.task
                LEFT JOIN series p ON p.id=json_extract(s.plan,'$.focus.parent')"""):
            key = stamp(row["plan"])
            if key not in cache:
                plan = json.loads(row["plan"])
                cache[key] = dict(episodes=_episodes(plan), focus=bool(plan.get("focus")),
                                  combo=bool(plan.get("combo")), rule=plan.get("rule_version"))
            summary = cache[key]
            choice = json.loads(row["choice"])
            side = row["side"]
            check(row["sealed"] and side in choice["sides"] and row["binding"]
                  and json.loads(row["bindings"])[side] == row["binding"])
            aid = row["id"]
            folder = directory(root, row["title"])
            source = dict(device=device, desk_task=row["task"], attempt_id=aid,
                          side=side, batch=row["batch"], source="web")
            owners = links[row["task"]]
            if owners:
                source.update(source="mcp", task_id=owners[0])
            attempts.append(dict(row, **summary, config=choice, source_ref=source, home=home,
                                 owners=owners, folder=folder, files=files))
            for address, archive in con.execute("SELECT path,archive FROM files WHERE attempt_id=?", (aid,)):
                archives[folder / archive].add((device, aid, address))
        claims = [dict(r, device=device, history=json.loads(r["payload"])["history"])
                  for r in _claims(con, tables)]
        return attempts, claims, history_version(con)


def _cache(path, summaries=None):
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as con, con:
        if summaries is None:
            if "mcp_history" not in _tables(con):
                return {}
            result = {}
            for key, raw in con.execute("SELECT digest,summary FROM mcp_history"):
                payload, digest = json.loads(raw)
                check(stamp([key, payload]) == digest)
                summary = json.loads(payload)
                summary["episodes"] = {int(i): v for i, v in summary["episodes"].items()}
                result[key] = summary
            return result
        con.execute("CREATE TABLE IF NOT EXISTS mcp_history(digest TEXT PRIMARY KEY, summary TEXT NOT NULL)")
        con.executemany("INSERT OR REPLACE INTO mcp_history VALUES (?,?)",
                        [(key, json.dumps([raw, stamp([key, raw])]))
                         for key, value in summaries.items() for raw in [json.dumps(value)]])


def _receipt(a, item, names, archives):
    job, variant = identifier(item["job"]), item["variant"]
    mix = a["side"] == "a"
    rank = 0 if mix else int(item["label"])
    address = (f"/jobs/{job}/artifacts/clip.mp4" if mix
               else f"/episodes/{job}/outputs/{rank}/{variant}")
    check(item["path"] == address and item["status"] == ("succeeded" if mix else "ready"))
    device = a["source_ref"]["device"]
    owner = (device, a["side"], job, variant, rank)
    receipts = a["files"][a["id"], address]
    if receipts:
        (archive, size, digest), = receipts
        path = a["folder"] / archive
        check(archives[path] == {(device, a["id"], address)})
    else:
        # Web preview/export normally writes the first receipt. Verify in place
        # without touching the peer ledger or rescuing a damaged receipt.
        check(a["source_ref"]["source"] == "web" and not item.get("archived_only"))
        info, _ = native_info(a["home"], dict(item, side=a["side"], batch=a["batch"]))
        path, size, digest = Path(info["path"]), info["size_bytes"], info["sha256"]
        check(not archives[path] and names[owner] == {path})
    check(path.parent == directory(a["folder"].parent, a["folder"].name, variant)
          and path.suffix == ".mp4" and path.resolve(strict=True) == path and path.is_file())
    if names[path] or names[owner]:
        check(names[path] == {owner} and names[owner] == {path})
    before = identity(path)
    check(before[2] == size > 0 and checksum(path) == digest and identity(path) == before)
    return dict(path=str(path), size=size, sha256=digest, variant=variant,
                job=job, label=item["label"], address=address)


def _delivery(a, unit, names, archives):
    live = a["live"]
    identifier(a["batch"])
    if a["side"] == "a":
        label = f"{unit['first']}–{unit['last']}"
        item, = [i for i in live["items"] if i["label"] == label]
        check(item["variant"] == "enhanced")
        if item["status"] == "no_suitable_clip":
            return dict(files=[], empty=True, job=identifier(item["job"]))
        items = [item]
    else:
        count = live["selected"]
        check(live["target"] == unit["target"] and 0 <= count <= unit["target"])
        items = [i for i in live["items"] if i["variant"] in unit["variants"]]
        check(len(items) == count * len(unit["variants"])
              and all(i["job"] == live["job"] for i in items)
              and {(i["variant"], i["label"]) for i in items}
              == {(v, str(n + 1)) for v in unit["variants"] for n in range(count)})
        if count == 0:
            check(live["empty"] and not live["errors"] and live["native"] != "failed")
            return dict(files=[], empty=True, job=identifier(live["job"]))
    return dict(files=[_receipt(a, i, names, archives) for i in items], empty=False)


def _matches(a, unit, span):
    eps = a["episodes"]
    kind = unit["kind"]
    if a["side"] != _SIDE[kind] or any(eps.get(i) != digest for i, digest in span):
        return False
    if kind == "mix":
        return not (a["focus"] or a["combo"]) or len(eps) == len(span)
    cfg = a["config"]
    return (not a["focus"] and len(eps) == len(span) and cfg["target"] == unit["target"]
            and set(unit["variants"]) <= set(cfg["variants"]) <= VARIANTS)


def _decide(plan, unit, span, attempts, claims, names, archives):
    kind, device = unit["kind"], plan["device"]
    binding = plan["bindings"][_SIDE[kind]]
    follow, failed = {}, {}
    completed = []
    for claim in claims:
        h = claim["history"]
        if h["span"] != span or h["kind"] != kind:
            continue
        if kind == "highlights" and (h["target"] != unit["target"]
                                     or not set(unit["variants"]) <= set(h["variants"])):
            continue
        ref = dict(source="mcp", device=claim["device"], op_id=claim["id"], task_id=claim["task_id"])
        if (claim["device"] != device or h["binding"] != binding
                or h["rule_version"] != unit.get("rule_version", _RULE[kind])
                or claim["state"] in ("failed", "blocked", "unknown") or follow):
            return dict(ref, action="conflict")
        follow = dict(ref, action="follow")
    for a in attempts:
        if not _matches(a, unit, span):
            continue
        ref = a["source_ref"]
        conflict = dict(ref, action="conflict")
        if ((a["rule"] or _RULE[kind]) != unit.get("rule_version", _RULE[kind])
                or (ref["device"] == device and a["binding"] != binding)
                or len(a["owners"]) > 1 or a["state"] in ("unknown", "isolated")):
            return conflict
        same_owner = (ref["device"] == device and ref.get("task_id")
                      and ref["task_id"] == follow.get("task_id"))
        if a["state"] == "done":
            # Until the producer publishes its verified receipts, this native
            # attempt is part of the live claim, not independent history.
            if not (same_owner and "op_id" in follow):
                completed.append(a)
        elif a["state"] not in ("cancelled", "rejected"):
            if ref["device"] != device or (follow and not same_owner):
                return conflict
            follow = follow or dict(ref, action="follow")
    for a in sorted(completed, key=lambda a: (a["finished"], a["id"]), reverse=True):
        try:
            if isinstance(a["live"], str):
                a["live"] = json.loads(a["live"])
            # Older receipts prove delivery but not separation from the episode opening.
            if ("prefixed" in unit.get("variants", ())
                    and a["live"].get("timings", {}).get("prefix_guard_ms") != OPENING_MS):
                continue
            result = _delivery(a, unit, names, archives)
            if "metrics" not in a:
                a["metrics"] = metrics(a)
            cost = a["metrics"]
            if kind == "mix":
                job = result["job"] if result["empty"] else result["files"][0]["job"]
                cost = cost["jobs"][job]
            result["historical_cost"] = dict(
                estimated_cny=str(cost["cny"]) if cost["cny"] is not None else None,
                calls=cost["calls"], partial=cost["partial"])
        except (sqlite3.Error, *_INVALID):
            failed = dict(a["source_ref"], action="conflict")
            continue
        return dict(a["source_ref"], action="reuse", **result)
    return failed or follow or dict(action="produce")


def find_many(homes: dict[str, Path], plan: dict, units: list[dict]) -> list[dict]:
    """Use one ledger snapshot per device for all requested production units."""
    attempts, claims, versions = [], [], {}
    names, archives = defaultdict(set), defaultdict(set)
    device = plan["device"]
    current = homes[device] / "control.sqlite3"
    try:
        episodes = _episodes(plan)
        summaries = _cache(current)
        previous = set(summaries)
        for device, home in homes.items():
            rows, pending, versions[device] = _read(home, device, summaries, names, archives)
            attempts.extend(rows)
            claims.extend(pending)
        added = {k: summaries[k] for k in summaries.keys() - previous}
        device = plan["device"]
        if added:
            _cache(current, added)
        return [dict(_decide(plan, u, _span(episodes, u), attempts, claims, names, archives),
                     versions=versions) for u in units]
    except (sqlite3.Error, *_INVALID):
        return [dict(action="conflict", device=device, source="ledger") for _ in units]


def find_work(homes: dict[str, Path], plan: dict, unit: dict) -> dict:
    return find_many(homes, plan, [unit])[0]
