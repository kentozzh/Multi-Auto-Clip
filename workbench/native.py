"""Loopback-only dedicated instances. Data, locks and endpoints belong to this deployment."""

import hashlib
import json
import os
import sys
from pathlib import Path

from .intake import stamp
from .quota import settings

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "runtime"


def configure(side):
    key = os.environ.get("DASHSCOPE_API_KEY")
    for k in list(os.environ):
        if k.startswith(("CLIPPER_", "QWEN_", "MAC_", "DASHSCOPE_", "AUTO_CLIP_")):
            del os.environ[k]
    src = ROOT / ("engines/a/src" if side == "a" else "engines/b")
    sys.path.insert(0, str(src))
    os.environ.update(
        PYTHONPATH=os.pathsep.join(map(str, (src, ROOT))),
        PYTHONDONTWRITEBYTECODE="1",
        NO_ALBUMENTATIONS_UPDATE="1",
        HF_HUB_OFFLINE="1",
        MAC_PHASE0="",
        MAC_REPLAY_STABLE_PROXY="0",
        MAC_WHISPER_SNAPSHOT=str(ROOT / ".cache/models/faster-whisper-base.en"),
        PATH=os.pathsep.join(
            [
                str(ROOT / "tools"),
                str(ROOT / ".cache/cuda-whisper/bin"),
                os.environ["PATH"],
            ]
        ),
    )
    if key:
        os.environ["DASHSCOPE_API_KEY"] = key


def config():
    data = json.loads((RUN / "local-reference/source.json").read_text(encoding="utf8"))
    p = data["snapshot"]["config"]["providers"]["bailian_main"]
    if (
        p["base_url"].rstrip("/") != "https://dashscope.aliyuncs.com/compatible-mode/v1"
        or p["api_key_env"] != "DASHSCOPE_API_KEY"
    ):
        raise ValueError("Unexpected provider")
    return data["snapshot"], data["models"]


def identity(side, home):
    from phasezero.inventory import binding

    return stamp(
        [
            side,
            str(home.resolve()),
            binding(side),
            config(),
            "native-v1",
            settings(home),
            [
                hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                for name in ("native.py", "worker.py", "performance.py", "quota.py", "adapters.py")
            ],
        ]
    )


def build(side, home, quota=None):
    snapshot, models = config()
    if side == "a":
        from auto_clip.api import create_app
        from auto_clip.config import ConfigSnapshot
        from auto_clip.jobs.store import JobStore

        store = JobStore(home / "auto/data")
        cfg = ConfigSnapshot.model_validate(snapshot).with_editing_strategy("enhanced")
        app = create_app(store, snapshot_loader=lambda: cfg)

        def match(batch, payload):
            with store._db() as db:
                r = db.execute(
                    "SELECT bundle_hash,config_hash FROM batches WHERE batch_id=?",
                    (batch,),
                ).fetchone()
                return bool(
                    r
                    and r["bundle_hash"] == payload["bundle"]
                    and r["config_hash"] == cfg.sha256
                )
    else:
        from clipper.web import create_app

        os.environ.update(
            QWEN_MODEL=models["model"], QWEN_REVIEW_MODEL=models["review_model"]
        )
        store = None
        from .adapters import model

        app = create_app(
            home / "highlight/jobs", model=model(quota) if quota else None, limit=1
        )

        def match(batch, payload):
            signature = hashlib.sha256(
                json.dumps(
                    [
                        payload["names"],
                        payload["hashes"],
                        sorted(payload["variants"]),
                        payload["target"],
                        payload["first"],
                        app.state.config,
                    ]
                ).encode()
            ).hexdigest()
            with app.state.store._connect() as db:
                return bool(
                    db.execute(
                        "SELECT 1 FROM submissions WHERE batch_id=? AND signature=?",
                        (batch, signature),
                    ).fetchone()
                )

    return app, store, match


def main():
    from .worker import main as serve

    serve()


if __name__ == "__main__":
    main()
