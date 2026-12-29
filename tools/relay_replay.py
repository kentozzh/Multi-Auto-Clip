"""Run real scheduling decisions on a virtual clock with frozen branch durations."""

from pathlib import Path
from tempfile import TemporaryDirectory


def replay(root: Path, shows, mode):
    from workbench.control import Coordinator
    from workbench.ledger import Ledger
    from workbench.resources import Capacity

    with TemporaryDirectory(dir=root) as folder:
        db = Ledger(Path(folder))
        order = []
        for i, (first, mix, highlight) in enumerate(shows):
            if not 0 < first <= mix or highlight <= 0:
                raise ValueError("Invalid trace")
            plan = dict(source="lab", episodes=[{}, {}, {}], bytes=700_000_000, fingerprint=str(i))
            choice = dict(sides=["a", "b"], mode=mode, max_files=144, variants=["highlight", "prefixed"])
            key = db.add(plan)
            db.seal(key, plan)
            db.confirm(key, str(i), choice, {"a": "a", "b": "b"})
            order.append(key)
        available = dict(ram=24000, disk=500000, vram=6500, cpu=20, gpu=20, nvenc=20, nvdec=20)
        c = Coordinator(db, {}, {}, Capacity(lambda: available))
        c.enable_staggered(relay=True)
        active, starts = {}, {}
        clock = 1.0

        def send(row, attempt, reservations=(), **kwargs):
            side, aid = attempt["side"], attempt["id"]
            n = order.index(row["id"])
            if side in active or (n, side) in starts:
                raise ValueError("Duplicate or overlapping same-side grant")
            if any(other != n for other, *_ in active.values()) and not reservations:
                raise ValueError("Missing cross-series reservation")
            if c.admit(side, row["plan"], row["choice"], reservations=reservations):
                raise ValueError("Insufficient resources for this trace")
            if not db.claim(aid):
                raise ValueError("Unexpected claim")
            db.update(aid, "active", batch=f"{side}{n}")
            starts[n, side] = clock - 1
            first, mix, high = shows[n]
            active[side] = (n, clock + (mix if side == "a" else high), clock + first, aid)

        def poll(row, attempt, now):
            side = attempt["side"]
            _, finish, first, aid = active[side]
            if now >= finish:
                db.update(aid, "done", live={"ready": 1})
                del active[side]
            elif side == "a" and now >= first:
                db.update(aid, "active", live={"ready": 1})
                c.next[aid] = finish

        c.send, c.poll = send, poll
        for _ in range(10 * len(shows)):
            c.step(clock)
            if not db.schedule():
                if len(starts) != 2 * len(shows):
                    raise ValueError("Lost submission")
                return dict(seconds=round(clock - 1, 3),
                            starts=[{side: round(starts[i, side], 3) for side in "ab"}
                                    for i in range(len(shows))])
            clock = min(t for side, (_, end, first, _) in active.items()
                        for t in ((first, end) if side == "a" else (end,)) if t > clock)
        raise ValueError("Queue did not drain")
