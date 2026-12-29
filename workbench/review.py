"""Create a self-contained offline human review sheet next to an audited export."""

import argparse
import json
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from .audit import check_report
from .intake import Gate, checksum

KINDS = {
    "fallback": "基础回退",
    "highlight": "独立高光",
    "prefixed": "高光＋起始集",
    "base": "基础剪法",
    "enhanced": "增强剪辑",
    "未知": "版本未知",
}


def playlist(folder, files):
    rows = []
    for x in files:
        path = (folder / x["file"]).resolve()
        if (
            not path.is_relative_to(folder.resolve())
            or path.suffix.lower() != ".mp4"
            or path.stat().st_size != x["bytes"]
            or checksum(path) != x["sha256"]
        ):
            raise Gate("归档路径或摘要异常")
        kind = x["outcome"] if x["side"] == "a" else x["variant"]
        rows.append(
            {
                "kind": KINDS[kind],
                "label": x["label"],
                "url": quote(path.relative_to(folder.resolve()).as_posix()),
                "sha256": x["sha256"],
            }
        )
    return sorted(rows, key=lambda x: list(KINDS.values()).index(x["kind"]))


def generate(path):
    path = path.resolve()
    data = json.loads(path.read_text(encoding="utf8"))
    check_report(data)
    items = playlist(path.parent, data["files"])
    if not items:
        raise Gate("没有已归档的成片")
    payload = json.dumps(
        {"report": checksum(path), "items": items}, ensure_ascii=False
    ).replace("<", "\\u003c")
    html = Path(__file__).with_name("review.html").read_text(encoding="utf8")
    out = path.with_name("review-" + uuid4().hex[:10] + ".html")
    with out.open("x", encoding="utf8") as f:
        f.write(html.replace("/*PLAYLIST*/", payload))
    print(out)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("report", type=Path)
    generate(cli.parse_args().report)
