"""Read-only, explicitly partial Facebook group observations via a bound OpenCLI tab."""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import sqlite3
import subprocess
from typing import Any
from urllib.parse import urlsplit

from . import config, core

MAX_METRIC = 2**63 - 1
METRICS = ("view_count", "reaction_count", "comment_count")
_ID = re.compile(r"[0-9]{1,25}")
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Only rendered group content; never read cookies, private messages, or internal APIs.
# A visible page is never evidence of complete group/comment pagination.
CAPTURE_JS = r'''(() => {
 const group = location.pathname.match(/^\/groups\/(\d+)(?:\/|$)/);
 if (!group || !['facebook.com','www.facebook.com','m.facebook.com'].includes(location.hostname)) return {error:'wrong_group'};
 const feed = document.querySelector('[role="feed"]');
 if (!feed) return {error:'feed_unavailable'};
 const groupId = group[1], items = [];
 const vnTime = new Date().getTimezoneOffset() === -420;
 const author = e => {const a=e.querySelector('a[href*="/groups/" i][href*="/user/" i]');
   const match=a?.getAttribute('href')?.match(/\/groups\/(\d+)\/user\/(\d+)/); return match?.[1]===groupId ? match[2] : null;};
 const date = (e,root=false) => !vnTime ? null : [...e.querySelectorAll('a[aria-label]')].filter(a=>!root || !a.closest('[role=article]')).map(a=>a.getAttribute('aria-label'))
   .find(x=>/\d{1,2}\s+Tháng\s+\d{1,2},\s*\d{4}/i.test(x||'')) || null;
 const clean = e => {try {return new URL(e.getAttribute('href'),location.origin).href.split('?')[0];} catch {return '';}};
 for (const card of [...feed.children].slice(0,200)) {
   const heading = card.querySelector('h2 a[href*="/groups/"][href*="/user/"]');
   const match = heading?.getAttribute('href')?.match(/\/groups\/(\d+)\/user\/(\d+)/);
   const uid = match?.[1]===groupId ? match[2] : null;
   const video = [...card.querySelectorAll('video,[aria-label="Video player"]')]
     .some(x=>!x.closest('[role="article"]'));
   const posts = [...new Set([...card.querySelectorAll('a[href*="/posts/"]')].map(clean)
     .filter(x=>new RegExp('^https://(?:www\\.|m\\.)?facebook\\.com/groups/'+groupId+'/posts/\\d+/?$').test(x)))];
   const post = posts.length===1 ? posts[0] : null;
   if (uid && video && post) {
     const controls=[...card.querySelectorAll('[role="button"][aria-label]')].filter(x=>!x.closest('[role="article"]'));
     const reaction=controls.find(x=>/^(Gỡ .+ khỏi bài viết|Bày tỏ cảm xúc Thích về bài viết)/i.test(x.getAttribute('aria-label')||''));
     const comments=controls.find(x=>/^Bình luận về bài viết/i.test(x.getAttribute('aria-label')||''));
     items.push({kind:'post',author_id:uid,url:post,date_label:date(card,true),
       reaction_text:reaction?.innerText?.trim()||null,comment_text:comments?.innerText?.trim()||null});
   }
   for (const comment of card.querySelectorAll('[role="article"][aria-label]')) {
     const uid=author(comment); if (!uid) continue;
     for (const a of comment.querySelectorAll('a[href*="/reel/"]')) {
       const u=clean(a), m=u.match(/^(?:https?:\/\/(?:www\.|m\.)?facebook\.com)?\/reel\/(\d+)\/?$/);
       if (m) items.push({kind:'comment_reel',author_id:uid,url:'https://www.facebook.com/reel/'+m[1],
                          date_label:date(comment),reaction_text:null,comment_text:null});
     }
   }
 }
 return {group_id:groupId,items:items.slice(0,500)};
})()'''


def _number(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_METRIC:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{1,18}", value.strip()):
        return int(value)
    return None


def _identifier(value: Any, label: str) -> str:
    value = str(value or "").strip()
    if not _ID.fullmatch(value):
        raise ValueError(f"{label} phải là ID Facebook dạng số.")
    return value


def configure(con, student_ref: str, group_id: str, profile_id: str) -> dict:
    student = core.get_student(con, student_ref)
    group_id = _identifier(group_id, "group_id")
    profile_id = _identifier(profile_id, "profile_id")
    owner = con.execute("SELECT student_id FROM facebook_items WHERE group_id=? AND profile_id=? AND student_id<>? LIMIT 1",
                        (group_id, profile_id, student["id"])).fetchone()
    if owner:
        raise ValueError("Facebook ID này có lịch sử của học viên khác; không thể chuyển tự động.")
    try:
        with con:
            con.execute("INSERT INTO facebook_accounts(student_id,group_id,profile_id) VALUES (?,?,?) "
                        "ON CONFLICT(student_id) DO UPDATE SET group_id=excluded.group_id, "
                        "profile_id=excluded.profile_id", (student["id"], group_id, profile_id))
    except sqlite3.IntegrityError:
        raise ValueError("Facebook ID này đã được gán cho học viên khác trong nhóm.") from None
    return {"student": student["code"], "group_id": group_id, "profile_id": profile_id}


def _date(label: Any) -> str | None:
    if not isinstance(label, str):
        return None
    match = re.search(r"\b(\d{1,2})\s+Tháng\s+(\d{1,2}),\s*(\d{4})\b", label, re.I)
    if not match:
        return None
    try:
        date = dt.date(int(match[3]), int(match[2]), int(match[1]))
        return date.isoformat() if date <= config.now_vn().date() else None
    except ValueError:
        return None


def _canonical_item(kind: str, value: Any, group: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("Thiếu URL Facebook.")
    u = urlsplit(value)
    if u.scheme != "https" or u.hostname not in ("facebook.com", "www.facebook.com", "m.facebook.com"):
        raise ValueError("URL Facebook không hợp lệ.")
    if u.username or u.password or u.port not in (None, 443):
        raise ValueError("URL Facebook không hợp lệ.")
    pattern = rf"/groups/{group}/posts/(\d+)/?" if kind == "post" else r"/reel/(\d+)/?"
    match = re.fullmatch(pattern, u.path)
    if not match:
        raise ValueError("URL bài hoặc Reel không hợp lệ.")
    key = f"{kind}:{match[1]}"
    url = (f"https://www.facebook.com/groups/{group}/posts/{match[1]}/" if kind == "post"
           else f"https://www.facebook.com/reel/{match[1]}")
    return key, url


def record_capture(con, student_ref: str, capture: Any, observed_at: Any = None) -> dict:
    """Save only records whose group and group author match the configured student."""
    student = core.get_student(con, student_ref)
    account = con.execute("SELECT * FROM facebook_accounts WHERE student_id=?", (student["id"],)).fetchone()
    if account is None:
        raise ValueError("Học viên chưa có cấu hình Facebook.")
    if not isinstance(capture, dict) or capture.get("group_id") != account["group_id"]:
        raise ValueError("Trang đang đọc không khớp nhóm Facebook đã cấu hình.")
    items = capture.get("items")
    if not isinstance(items, list) or len(items) > 500:
        raise ValueError("Danh sách bài Facebook không hợp lệ.")
    now = core.parse_timestamp(observed_at or config.now_vn())
    if now > config.now_vn() + dt.timedelta(minutes=5):
        raise ValueError("Thời điểm thu thập không thể ở tương lai.")
    timestamp = now.isoformat(timespec="seconds")
    accepted = {}
    for item in items:
        if not isinstance(item, dict) or item.get("author_id") != account["profile_id"]:
            continue
        kind = item.get("kind")
        if kind not in ("post", "comment_reel"):
            continue
        try:
            key, url = _canonical_item(kind, item.get("url"), account["group_id"])
        except (ValueError, TypeError):
            continue
        # A commenter may share another person's Reel. It is evidence of a share,
        # not verified ownership of a video by the student.
        values = {"view_count": None,
                  "reaction_count": _number(item.get("reaction_text")) if kind == "post" else None,
                  "comment_count": _number(item.get("comment_text")) if kind == "post" else None}
        accepted[key] = (kind, url, _date(item.get("date_label")), values)
    with con:
        run = con.execute("INSERT INTO facebook_runs(student_id,group_id,profile_id,finished_at,status,error) "
                          "VALUES (?,?,?,?,'partial',?)", (student["id"], account["group_id"],
                           account["profile_id"], timestamp, "Chỉ đọc phần đang hiển thị; chưa xác nhận độ phủ."))
        for key, (kind, url, day, values) in accepted.items():
            con.execute("INSERT INTO facebook_items(student_id,group_id,profile_id,item_key,kind,url,published_date) "
                        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(group_id,profile_id,item_key) DO UPDATE SET "
                        "published_date=COALESCE(facebook_items.published_date,excluded.published_date)",
                        (student["id"], account["group_id"], account["profile_id"], key, kind, url, day))
            row = con.execute("SELECT id FROM facebook_items WHERE group_id=? AND profile_id=? AND item_key=?",
                              (account["group_id"], account["profile_id"], key)).fetchone()
            con.execute("INSERT OR IGNORE INTO facebook_metric_snapshots"
                        "(item_id,run_id,observed_at,view_count,reaction_count,comment_count) VALUES (?,?,?,?,?,?)",
                        (row["id"], run.lastrowid, timestamp, *(values[k] for k in METRICS)))
    return {"student": student["code"], "status": "insufficient_data", "observed": len(accepted),
            "note": "Chỉ là phần hiển thị; link trong bình luận chưa xác minh chủ video."}


def sync(con, student_ref: str, session: str) -> dict:
    if not _SESSION.fullmatch(session or ""):
        raise ValueError("Tên phiên OpenCLI chỉ gồm chữ, số, gạch dưới hoặc gạch ngang.")
    if not shutil.which("opencli"):
        raise ValueError("Không tìm thấy OpenCLI; cần phiên trình duyệt Facebook đã kết nối.")
    try:
        result = subprocess.run(["opencli", "browser", "eval", CAPTURE_JS, "--session", session],
                                capture_output=True, text=True, timeout=30, check=False,
                                env=config.child_env())
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Không đọc được phiên OpenCLI; kiểm tra kết nối trình duyệt.") from None
    if result.returncode != 0:
        raise ValueError("OpenCLI không đọc được trang nhóm; kiểm tra phiên và đăng nhập.")
    try:
        envelope = json.loads(result.stdout)
        capture = envelope.get("data") if isinstance(envelope, dict) and envelope.get("ok") is True else None
    except (ValueError, RecursionError):
        capture = None
    if not isinstance(capture, dict) or capture.get("error"):
        raise ValueError("Không đọc được bảng bài của nhóm Facebook trong phiên OpenCLI.")
    return record_capture(con, student_ref, capture)


def observe(con, student_ref: str, url: str, values: dict) -> None:
    """Save a teacher's explicitly transcribed observation for an already seen item."""
    student = core.get_student(con, student_ref)
    account = con.execute("SELECT * FROM facebook_accounts WHERE student_id=?", (student["id"],)).fetchone()
    if not account:
        raise ValueError("Học viên chưa có cấu hình Facebook.")
    kind = "comment_reel" if "/reel/" in url else "post"
    key, _ = _canonical_item(kind, url, account["group_id"])
    item = con.execute("SELECT id FROM facebook_items WHERE student_id=? AND group_id=? AND profile_id=? AND item_key=?",
                       (student["id"], account["group_id"], account["profile_id"], key)).fetchone()
    if not item:
        raise ValueError("Bài này chưa được quan sát trong nhóm cho học viên này.")
    if not any(v is not None for v in values.values()):
        raise ValueError("Cần ít nhất một chỉ số quan sát được.")
    if any(v is not None and (type(v) is not int or v < 0 or v > MAX_METRIC) for v in values.values()):
        raise ValueError("Chỉ số phải là số nguyên không âm.")
    timestamp = config.now_vn().isoformat(timespec="seconds")
    with con:
        try:
            con.execute("INSERT INTO facebook_metric_snapshots(item_id,observed_at,view_count,reaction_count,comment_count,source) VALUES (?,?,?,?,?,'manual')",
                        (item["id"], timestamp, *(values.get(k) for k in METRICS)))
        except sqlite3.IntegrityError:
            raise ValueError("Đã có lần đo cho bài này trong cùng giây; thử lại sau.") from None


def items(con, student_ref: str) -> list[dict]:
    student = core.get_student(con, student_ref)
    rows = con.execute("SELECT i.*, m.observed_at, m.view_count, m.reaction_count, m.comment_count, m.source FROM facebook_items i "
        "JOIN facebook_accounts a ON a.student_id=i.student_id AND a.group_id=i.group_id AND a.profile_id=i.profile_id "
        "LEFT JOIN facebook_metric_snapshots m ON m.id=(SELECT id FROM facebook_metric_snapshots WHERE item_id=i.id ORDER BY observed_at DESC,id DESC LIMIT 1) "
        "WHERE i.student_id=? ORDER BY i.published_date DESC,i.id DESC", (student["id"],)).fetchall()
    return [dict(row) for row in rows]


def record_failure(con, student_ref: str, message: str) -> None:
    student = core.get_student(con, student_ref)
    account = con.execute("SELECT * FROM facebook_accounts WHERE student_id=?", (student["id"],)).fetchone()
    if account:
        with con:
            con.execute("INSERT INTO facebook_runs(student_id,group_id,profile_id,finished_at,status,error) VALUES (?,?,?,?,'failed',?)",
                        (student["id"],account["group_id"],account["profile_id"],config.now_vn().isoformat(timespec="seconds"),message))


def unconfigure(con, student_ref: str) -> None:
    student = core.get_student(con, student_ref)
    with con:
        con.execute("DELETE FROM facebook_accounts WHERE student_id=?", (student["id"],))
