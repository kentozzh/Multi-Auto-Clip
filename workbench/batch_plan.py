"""Freeze production options and selected windows without touching the engines."""

from collections import Counter
from math import lcm

from pydantic import ValidationError

from . import contracts, resources
from .batch_store import SNAPSHOT_TTL, StoreError, cursor_snapshot, load_snapshot, page, save_snapshot
from .control import Coordinator
from .intake import Gate, count
from .manifest import iso_time
from .mcp_contract import Options, RetryPolicy, validate_call


WINDOW_VERSION = 1
WINDOW_WIDTHS = (2, 3, 4)
OVERLAP_SCALE = lcm(*range(1, 2 * max(WINDOW_WIDTHS) + 1))


def windows(first: int, last: int, count: int | None) -> list[tuple[int, int]]:
    """Enumerate native order or choose a strict subset by coverage and overlap."""
    candidates = [(start, start + width - 1) for width in WINDOW_WIDTHS
                  for start in range(first, last - width + 2)]
    if count is None or count >= len(candidates):
        return candidates

    masks = {pair: ((1 << (pair[1] - pair[0] + 1)) - 1) << (pair[0] - first)
             for pair in candidates}
    overlap = dict.fromkeys(candidates, 0)
    by_width = Counter()
    covered = 0
    chosen = []

    def rank(pair):
        width = pair[1] - pair[0] + 1
        return (-(masks[pair] & ~covered).bit_count(), by_width[width], overlap[pair], pair[0], width)

    for _ in range(count):
        pair = min(masks, key=rank)
        mask = masks.pop(pair)
        covered |= mask
        by_width[mask.bit_count()] += 1
        chosen.append(pair)
        for other, other_mask in masks.items():
            intersection = (mask & other_mask).bit_count()
            if intersection:
                union = (mask | other_mask).bit_count()
                # The common denominator makes ties exact for every possible width.
                overlap[other] = max(overlap[other], intersection * (OVERLAP_SCALE // union))
    return chosen


def _episode_range(value, first, last):
    bounds = value.get("range", {"first": first, "last": last})
    if bounds["first"] < first or bounds["last"] > last:
        raise StoreError("UNSUPPORTED_OPTIONS")
    return bounds


def resolve_options(series: dict, defaults: dict, override: dict) -> dict:
    """Resolve option sources, branch ranges, output targets and ordered windows."""
    try:
        defaults = Options.model_validate(defaults).model_dump(exclude_none=True)
        override = Options.model_validate(override).model_dump(exclude_none=True)
    except ValidationError:
        raise StoreError("UNSUPPORTED_OPTIONS") from None

    combined = defaults | override
    mix = combined.get("mix", {"mode": "all"})
    highlights = combined.get("highlights", {"variants": ["highlight", "prefixed"]})
    target = highlights.get("target", {"mode": "episodes"})
    if mix["mode"] == "off" and not highlights["variants"]:
        raise StoreError("UNSUPPORTED_OPTIONS")
    first, last = series["episodes"][0]["index"], series["episodes"][-1]["index"]
    mix_range = _episode_range(mix, first, last)
    highlights_range = _episode_range(highlights, first, last)

    mix_mode = mix["mode"]
    requested = mix.get("count")
    candidate_count = 0 if mix_mode == "off" else count(mix_range["last"] - mix_range["first"] + 1)
    skip_reasons = []
    if mix_mode != "off" and not candidate_count:
        skip_reasons.append({"branch": "mix", "code": "MIX_REQUIRES_TWO_EPISODES"})
    strict_subset = mix_mode == "produce_n" and requested < candidate_count
    limit = requested if strict_subset else None
    selected = windows(mix_range["first"], mix_range["last"], limit) if candidate_count else []
    selection_target = requested if mix_mode == "select_n" else None
    mix = dict(mix, range=mix_range, candidate_count=candidate_count, max_files=len(selected),
               selection_target=selection_target, shortfall=max(0, (requested or 0) - candidate_count),
               window_version=WINDOW_VERSION, windows=[list(pair) for pair in selected],
               strict_subset=strict_subset)

    length = highlights_range["last"] - highlights_range["first"] + 1
    target_count = {"episodes": length, "half": (length + 1) // 2, "fixed": target.get("count")}[
        target["mode"]]
    variants = highlights["variants"]
    if variants and target_count >= 2**53:
        raise StoreError("UNSUPPORTED_OPTIONS")
    per_variant = dict.fromkeys(variants, target_count)
    highlights = dict(highlights, range=highlights_range, target=target, per_variant=per_variant,
                      target_count=target_count if variants else 0, max_files=sum(per_variant.values()))

    option_sources = {key: "override" if key in override else "defaults" if key in defaults else "service"
                      for key in ("mix", "highlights", "schedule")}
    return dict(mix=mix, highlights=highlights, schedule=combined.get("schedule", "auto"),
                option_sources=option_sources, skip_reasons=skip_reasons)


def prepare_series(c: Coordinator, series: dict, defaults: dict, override: dict) -> dict:
    """Bind resolved options to the current coordinator for preview or single-series start."""
    options = resolve_options(series, defaults, override)
    mix, highlights = options["mix"], options["highlights"]
    a, b = bool(mix["max_files"]), bool(highlights["max_files"])
    requested = options["schedule"]
    supported = ["sequential"]
    limitation = None
    if c.device == "cpu":
        limitation = "CPU_SEQUENTIAL_ONLY"
    elif not (a and b) or mix["strict_subset"] or mix["range"] != highlights["range"]:
        limitation = "SEQUENTIAL_BRANCHES"
    else:
        bounds = mix["range"]
        common = {"episodes": [ep for ep in series["episodes"]
                               if bounds["first"] <= ep["index"] <= bounds["last"]]}
        supported = [mode for mode in c.schedules(common, highlights["variants"])
                     if mode in {"sequential", "staggered", "relay"}]

    schedule_reason = None
    if requested == "auto":
        schedule = supported[0]
    elif requested in supported:
        schedule = requested
    else:
        schedule = "sequential"
        schedule_reason = limitation or "SCHEDULE_UNAVAILABLE"

    max_files = mix["max_files"] + highlights["max_files"]
    choice = None
    if max_files:
        try:
            choice = contracts.options(series, a, b, highlights["target_count"], highlights["variants"],
                                       schedule, supported)
        except Gate:
            raise StoreError("UNSUPPORTED_OPTIONS") from None
        choice.update(total=mix["max_files"], max_files=max_files)
    skip_reasons = options.pop("skip_reasons")
    options.update(schedule=schedule, requested_schedule=requested, schedule_reason=schedule_reason)
    return dict(series, options=options, choice=choice, max_files=max_files, skip_reasons=skip_reasons)


def _public_series(series):
    options = series["options"]
    return dict(kind="series", series_id=series["series_id"], title=series["title"],
                episode_count=len(series["episodes"]), max_files=series["max_files"],
                options=dict(options, mix={k: v for k, v in options["mix"].items() if k != "windows"}),
                skip_reasons=series["skip_reasons"], disk_bytes=series["disk_bytes"])


def _build_plan(c, manifest, args, now):
    groups = {group["series_id"]: group for group in manifest["groups"]}
    selected = args.get("series_ids")
    selected_ids = groups.keys() if selected is None else set(selected)
    overrides = {entry["series_id"]: entry["options"] for entry in args.get("overrides", ())}
    if selected_ids - groups.keys() or overrides.keys() - selected_ids:
        raise StoreError("UNSUPPORTED_OPTIONS")

    files = {row["file_ref"]: row for row in manifest["files"]}
    source = {key: manifest[key] for key in ("source", "root", "workbook") if key in manifest}
    source["files"] = []
    series = []
    unknowns = set()
    accepted_count = 0
    for ref, group in groups.items():
        if ref not in selected_ids:
            continue
        entry = prepare_series(c, group, args.get("defaults", {}), overrides.get(ref, {}))
        episode_files = [files[ep["file_ref"]] for ep in group["episodes"]]
        source["files"].extend(episode_files)
        disk_bytes = 0
        if entry["choice"]:
            accepted_count += 1
            unknowns.add("MEDIA_DURATIONS")
            sizes = [row.get("size") for row in episode_files]
            if None in sizes:
                unknowns.add("SOURCE_BYTES")
                disk_bytes = None
            else:
                disk_bytes = resources.estimate(dict(group, bytes=sum(sizes)), entry["choice"])
        entry["disk_bytes"] = disk_bytes
        series.append(entry)

    issues = [] if selected is not None else [
        dict(kind="source_issue", **{key: row[key] for key in ("code", "file_ref", "series_id", "row", "relative_path")
                                     if key in row})
        for row in manifest["issues"]
    ]
    disk_bytes = None if "SOURCE_BYTES" in unknowns else sum(entry["disk_bytes"] for entry in series)
    summary = dict(accepted_count=accepted_count, skipped_count=len(series) - accepted_count,
                   issue_count=len(issues), max_files=sum(entry["max_files"] for entry in series),
                   disk_bytes=disk_bytes, unknowns=sorted(unknowns))
    return dict(created_at=now, manifest_id=args["manifest_id"], device=c.device, bindings=c.bindings,
                source=source, series=series, issues=issues, summary=summary,
                retry_policy=RetryPolicy.model_validate(args.get("retry_policy", {})).model_dump())


def preview(c: Coordinator, args: dict, now: float) -> dict:
    """Persist an independent plan or read another page of the same frozen plan."""
    args = validate_call("preview_batch", args)
    if "cursor" in args:
        ref = cursor_snapshot(args["cursor"])
        try:
            plan = load_snapshot(c.db, ref, "plan", now)
        except StoreError:
            raise StoreError("CURSOR_EXPIRED") from None
    else:
        manifest = load_snapshot(c.db, args["manifest_id"], "manifest", now)
        plan = _build_plan(c, manifest, args, now)
        ref = save_snapshot(c.db, "plan", plan, now)
    rows = [_public_series(entry) for entry in plan["series"]] + plan["issues"]
    return dict(**page(rows, args, ref, db=c.db), **plan["summary"], plan_id=ref,
                expires_at=iso_time(plan["created_at"] + SNAPSHOT_TTL))
