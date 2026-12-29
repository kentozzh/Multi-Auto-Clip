from copy import deepcopy

import pytest

from .test_relay import queued, states


def live(side, count, total):
    items = [dict(path="/file/"+str(i), status="succeeded" if side=="a" else "ready")
             for i in range(count)]
    return dict(ready=count, expected=total, items=items, errors=0,
                native="running" if count < total else "completed")


def prior():
    return dict(choice=dict(mode="relay", sides=["a","b"], variants=["highlight","prefixed"],
                            total=234, target=80, max_files=394),
                latest=[dict(attempt=1, side="a", state="active", live=live("a",119,234)),
                        dict(attempt=1, side="b", state="done", live=live("b",160,160))])


def test_reservation_counts_unpublished_outputs_without_mutating_order():
    from workbench.resources import outstanding, estimate
    row = prior()
    before = deepcopy(row)
    reduced = outstanding(row)
    assert row == before
    assert reduced["max_files"] == 115
    assert estimate({"bytes": 12345}, reduced) == 10*2**30 + 4*12345 + 115*360000000


@pytest.mark.parametrize("bad", ["count","unknown","retry","stale","duplicate","reason","path"])
def test_never_claim_unverified_space(bad):
    from workbench.resources import outstanding
    row = prior()
    a = row["latest"][0]
    if bad == "count":
        a["live"]["ready"] = 400
    elif bad == "unknown":
        a["state"] = "unknown"
    elif bad == "retry":
        a["attempt"] = 2
    elif bad == "stale":
        a["live"]["expected"] = 233
    elif bad == "reason":
        a["why"] = "query failed"
    elif bad == "duplicate":
        a["live"]["items"][0] = a["live"]["items"][1]
    else:
        del a["live"]["items"][0]["path"]
    assert outstanding(row)["max_files"] == 394


def test_handoff_uses_live_remaining_space_and_keeps_ten_gib(tmp_path):
    from workbench.resources import Capacity
    c, keys = queued(tmp_path,2)
    a,b = c.db.view(keys[0])["latest"]
    c.db.update(a["id"], "active", batch="a", live=live("a",1,1))
    c.db.update(b["id"], "done", batch="b", live=live("b",2,2))
    c.next[a["id"]] = 100
    capacity = dict(ram=16000, vram=7000, nvdec=0, nvenc=0, gpu=0, cpu=5, disk=11000)
    c.admit = Capacity(lambda: capacity)
    c.step(1)
    assert states(c, keys)[1] == ["delayed","resource"]
    capacity["disk"] = 11500
    c.step(20)
    assert states(c, keys)[1] == ["delayed","active"]
    assert c.admit.last["reserved_bytes"] == 4*30
