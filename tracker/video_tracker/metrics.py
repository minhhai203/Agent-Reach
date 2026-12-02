"""Per-video observations and changes between adjacent calendar periods in Vietnam."""

from __future__ import annotations

import datetime as dt
from typing import Any

from . import config, core

FIELDS = ("view_count", "like_count", "comment_count")
MAX_VALUE = 2**63 - 1


def from_collector(entry: dict) -> dict:
    """Unusable platform values are missing; zero is a valid measurement."""
    return {field: value if type(value := entry.get(field)) is int and 0 <= value <= MAX_VALUE
            else None for field in FIELDS}


def validate(value: Any) -> dict:
    """Validate an untrusted ingest observation without coercing values."""
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(FIELDS):
        raise ValueError("metrics phải là đối tượng view_count, like_count, comment_count.")
    for field in FIELDS:
        number = value.get(field)
        if number is not None and (type(number) is not int or not 0 <= number <= MAX_VALUE):
            raise ValueError(f"metrics.{field} phải là số nguyên không âm hoặc null.")
    return {field: value.get(field) for field in FIELDS}


def record_snapshots(con, student_id: int, platform: str, videos: list[dict],
                     observed_at: Any, sync_run_id: int) -> None:
    """Record one observation per owned video and second; repeated pushes are idempotent."""
    observed = core.parse_timestamp(observed_at).isoformat(timespec="seconds")
    with con:
        for video in videos:
            if not video.get("countable", True):
                continue
            values = validate(video.get("metrics"))
            con.execute(
                "INSERT OR IGNORE INTO video_metric_snapshots"
                " (video_id, sync_run_id, observed_at, view_count, like_count, comment_count)"
                " SELECT id, ?, ?, ?, ?, ? FROM videos"
                " WHERE student_id = ? AND platform = ? AND video_key = ? AND countable = 1",
                (sync_run_id, observed, *(values[f] for f in FIELDS), student_id, platform,
                 video["video_key"]),
            )


def history(con, student_ref: str, period: str = "day", count: int = 7, offset: int = 0) -> dict:
    """Changes between latest observations in adjacent calendar periods, not interpolation."""
    if period not in ("day", "week"):
        raise ValueError("period phải là day hoặc week.")
    if type(count) is not int or not 1 <= count <= 52:
        raise ValueError("count phải từ 1 đến 52.")
    if type(offset) is not int or not 0 <= offset <= 5200:
        raise ValueError("offset phải từ 0 đến 5200.")
    student = core.get_student(con, student_ref)
    now = config.now_vn()
    today = now.date()
    step = dt.timedelta(days=1 if period == "day" else 7)
    current = (today if period == "day" else today - dt.timedelta(days=today.weekday())) - offset * step
    first = current - count * step
    videos = con.execute(
        "SELECT id, platform, url, title, published_date FROM videos"
        " WHERE student_id = ? AND countable = 1 ORDER BY published_date DESC, id DESC",
        (student["id"],),
    ).fetchall()
    rows = con.execute(
        "SELECT m.* FROM video_metric_snapshots m JOIN videos v ON v.id = m.video_id"
        " WHERE v.student_id = ? AND m.observed_at >= ? AND m.observed_at < ? AND m.observed_at <= ?"
        " ORDER BY m.observed_at, m.id",
        (student["id"], dt.datetime.combine(first, dt.time.min, tzinfo=config.TZ).isoformat(),
         dt.datetime.combine(current + step, dt.time.min, tzinfo=config.TZ).isoformat(),
         now.isoformat(timespec="seconds")),
    ).fetchall()
    latest: dict[tuple[str, int, dt.date], dict] = {}
    for row in rows:
        day = core.parse_timestamp(row["observed_at"]).date()
        start = day if period == "day" else day - dt.timedelta(days=day.weekday())
        latest[("video", row["video_id"], start)] = dict(row)
    fb_videos = con.execute(
        "SELECT i.id, 'facebook' platform, i.url, '' title, i.published_date, i.kind FROM facebook_items i "
        "JOIN facebook_accounts a ON a.student_id=i.student_id AND a.group_id=i.group_id AND a.profile_id=i.profile_id "
        "WHERE i.student_id=? ORDER BY i.published_date DESC,i.id DESC", (student["id"],)).fetchall()
    fb_rows = con.execute(
        "SELECT m.* FROM facebook_metric_snapshots m JOIN facebook_items i ON i.id=m.item_id "
        "JOIN facebook_accounts a ON a.student_id=i.student_id AND a.group_id=i.group_id AND a.profile_id=i.profile_id "
        "WHERE i.student_id=? AND m.observed_at>=? AND m.observed_at<? AND m.observed_at<=? ORDER BY m.observed_at,m.id",
        (student["id"], dt.datetime.combine(first, dt.time.min, tzinfo=config.TZ).isoformat(),
         dt.datetime.combine(current + step, dt.time.min, tzinfo=config.TZ).isoformat(), now.isoformat(timespec="seconds"))).fetchall()
    for row in fb_rows:
        day = core.parse_timestamp(row["observed_at"]).date()
        start = day if period == "day" else day - dt.timedelta(days=day.weekday())
        latest[("facebook", row["item_id"], start)] = dict(row)
    result = []
    for video in [*videos, *fb_videos]:
        fb = video["platform"] == "facebook"
        fields = ("view_count", "reaction_count", "comment_count") if fb else FIELDS
        periods = []
        for index in range(count):
            start = current - index * step
            key = "facebook" if fb else "video"
            current_row = latest.get((key, video["id"], start))
            previous_row = latest.get((key, video["id"], start - step))
            values = {f: current_row[f] if current_row else None for f in fields}
            delta = {}
            for f in fields:
                previous = previous_row[f] if previous_row else None
                delta[f] = values[f] - previous if values[f] is not None and previous is not None else None
            periods.append({"start": start.isoformat(), "end": (start + step - dt.timedelta(days=1)).isoformat(),
                            "observed_at": current_row["observed_at"] if current_row else None,
                            "baseline_at": previous_row["observed_at"] if previous_row else None,
                            "values": values, "change": delta,
                            **({"source": current_row["source"] if current_row else None} if fb else {})})
        result.append({**dict(video), "periods": periods})
    return {"student": student, "period": period, "offset": offset, "timezone": "Asia/Ho_Chi_Minh",
            "generated_at": now.isoformat(timespec="seconds"), "videos": result}


REPORT_FIELDS = ("view_count", "comment_count")


def _empty_totals() -> dict:
    return {"videos": 0, "measured": 0, "with_baseline": 0,
            "total": {f: 0 for f in REPORT_FIELDS}, "growth": {f: 0 for f in REPORT_FIELDS},
            "total_known": {f: 0 for f in REPORT_FIELDS}, "growth_known": {f: 0 for f in REPORT_FIELDS}}


def _add(totals: dict, period: dict) -> None:
    totals["videos"] += 1
    if period["observed_at"]:
        totals["measured"] += 1
    if period["observed_at"] and period["baseline_at"]:
        totals["with_baseline"] += 1
    for f in REPORT_FIELDS:
        value, change = period["values"].get(f), period["change"].get(f)
        if value is not None:
            totals["total"][f] += value
            totals["total_known"][f] += 1
        if change is not None:
            totals["growth"][f] += change
            totals["growth_known"][f] += 1


def week_summary(con, students: list[dict], week_offset: int = -1) -> dict:
    """Views/comments per platform for one Monday–Sunday week, for the weekly report.

    For every video of the given (active) students: ``total`` sums the latest cumulative
    value measured inside the week; ``growth`` sums (latest in week − latest in the previous
    week) only for videos measured in both weeks. ``*_known`` count how many videos each
    sum covers, so missing measurements are never treated as zero.
    """
    if type(week_offset) is not int or week_offset > 0:
        raise ValueError("week_offset phải <= 0.")
    platforms: dict[str, dict] = {}
    per_student = []
    for student in students:
        data = history(con, student["code"], "week", 1, -week_offset)
        mine: dict[str, dict] = {}
        for video in data["videos"]:
            period = video["periods"][0]
            for bucket in (platforms, mine):
                _add(bucket.setdefault(video["platform"], _empty_totals()), period)
        per_student.append({"code": student["code"], "name": student["name"], "platforms": mine})
    start, end = core.week_bounds(week_offset)
    return {"week_start": start.isoformat(), "week_end": end.isoformat(),
            "fields": list(REPORT_FIELDS), "platforms": platforms, "students": per_student}
