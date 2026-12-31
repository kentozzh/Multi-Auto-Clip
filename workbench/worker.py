"""Loopback worker using the deployment's native APIs and pinned review policy."""

import argparse
import asyncio
import hmac
import os
from pathlib import Path

import uvicorn
from fastapi import HTTPException
from fastapi.responses import Response

from . import native
from .native import ROOT, RUN
from .output import install_a, install_b
from .performance import MIX, REVIEW, apply_profile
from .quota import Quota, settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("side", choices=["a", "b"])
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    side = args.side
    secret = os.environ.pop("BENCH_SECRET")
    home = Path(os.environ.pop("BENCH_HOME")).resolve()
    if home.parent != RUN or not home.name.startswith("desk-") or Path.cwd() != ROOT:
        raise ValueError("Isolated root required")
    adapter = native
    if home.name.endswith("-cpu"):
        from . import cpu as adapter
    adapter.configure(side)
    policy = settings(home)
    anchor = Path(os.environ.pop("BENCH_IDENTITY_HOME", str(home)))
    binding = adapter.identity(side, anchor)
    if binding != os.environ.pop("BENCH_BINDING"):
        raise ValueError("Deployment mismatch")
    if policy != settings(home):
        raise ValueError("Quota policy changed")
    quota = Quota(home, policy) if policy else None
    relay = REVIEW and home.name == "desk-v1" and not policy and not MIX
    flags = apply_profile(side, REVIEW, windows=relay, mix=MIX and adapter is native)
    if side == "b":
        from clipper import web

        install_b(web, home)
        from clipper import batch
        from .prefix import OPENING_MS, install
        # The native store keys submissions on the CLIPPER_* configuration.
        # Do not return a pre-guard batch when the desk requests a fresh cut.
        os.environ["CLIPPER_PREFIX_GUARD_MS"] = str(OPENING_MS)
        os.environ["CLIPPER_DESK_SELECTION_REVISION"] = "2"
        background = REVIEW and home.name == "desk-v1" and not policy
        install(batch, home, pipeline=background and "B02" in flags, background=background)
    app, store, match = adapter.build(side, home, quota) if quota else adapter.build(side, home)
    if side == "a":
        install_a(store, home)

    @app.middleware("http")
    async def restrict(request, call_next):
        if request.headers.get(
            "host"
        ) != f"127.0.0.1:{args.port}" or not hmac.compare_digest(
            request.headers.get("x-internal", "").encode(), secret.encode()
        ):
            return Response(status_code=403)
        return await call_next(request)

    @app.get("/internal/ready")
    def ready():
        active = server.started and not server.should_exit
        if side == "b":
            active = (
                active
                and bool(app.state.scheduler._owner)
                and all(w.is_alive() for w in app.state.scheduler._workers)
            )
        return {"ready": active, "binding": binding, "review": flags}

    @app.post("/internal/check/{batch}")
    def check(batch: str, payload: dict):
        try:
            return {"match": match(batch, payload)}
        except (TypeError, KeyError):
            raise HTTPException(400) from None

    @app.post("/internal/stop")
    def stop():
        server.should_exit = True
        return {"stopping": True}

    # B mounts its dashboard at "/" last. Keep dedicated endpoints ahead of that mount.
    app.router.routes.sort(key=lambda route: not route.path.startswith("/internal/"))

    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=args.port, access_log=False, log_level="warning"
        )
    )
    if side == "a":
        from auto_clip.cli import _serve_with_worker

        options = {}
        if quota:
            from .adapters import registry_pool

            options["registry_pool"] = registry_pool(quota)
        from .source_clock import guard
        from .mix import scheduling, track_enhancement
        from .prefix import relay_batch
        from .stable_ocr import accelerated
        from .verified_overlap import parallel_checks

        with (guard(REVIEW), track_enhancement(), scheduling("A03" in flags), parallel_checks(relay, home=home, shared=True),
              accelerated(relay, eligible=lambda batch: relay_batch(home, "a", batch), decode=True)):
            asyncio.run(_serve_with_worker(server, store, **options))
    else:
        server.run()


if __name__ == "__main__":
    main()
