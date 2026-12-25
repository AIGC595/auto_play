#!/usr/bin/env python3
"""极星会活动监控（独立脚本，仅依赖 Python 标准库）。

功能：
  1. 发现新活动时发送邮件（含报名状态）；
  2. 已发布活动的报名开始时间到达时，单独发送「开始报名」邮件；
  3. 状态持久化，重启不重复提醒。

用法：
  python gitfund_monitor_standalone.py            # 持续监控（Ctrl+C 停止）
  python gitfund_monitor_standalone.py --once     # 只检查一次
  python gitfund_monitor_standalone.py --test-mail

邮件配置：在脚本同目录放 .env（QQ_EMAIL / QQ_AUTH_CODE / MAIL_TO），
或在脚本上级目录的 backend/.env 中配置。
"""

import argparse
import hashlib
import html
import json
import logging
import os
import random
import smtplib
import sys
import time
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(
    os.environ.get("GITFUND_MONITOR_DATA_DIR", "").strip()
    or SCRIPT_DIR / "gitfund_monitor_data"
).expanduser().resolve()
ENV_CANDIDATES = (
    SCRIPT_DIR / ".env",
    SCRIPT_DIR.parent / "backend" / ".env",
)
API_BASE = "https://api.itkol.top"
APP_ID = "gitfund_web_apiKey"
APP_VERSION = "gitfund_web"
ACTIVITY_URL = "https://www.gitfund.cn/activity/{}"
STATE_FILE = DATA_DIR / "state.json"
HISTORY_FILE = DATA_DIR / "new_activities.json"
ACTIVITIES_FILE = DATA_DIR / "activities.json"
LOCK_FILE = DATA_DIR / ".run.lock"
STATE_VERSION = 4
HISTORY_LIMIT = 200
ACTIVITY_DESC_LIMIT = 240
PAGE_SIZE = 100
MAX_PAGES = 30
HTTP_TIMEOUT = 30
FAILURE_ALERT_THRESHOLD = 3
STALE_LOCK_SECONDS = 180
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 120

log = logging.getLogger("gitfund-standalone-monitor")


def load_env():
    loaded = []
    for env_file in ENV_CANDIDATES:
        if not env_file.exists():
            continue
        for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
        loaded.append(str(env_file))
    return loaded


def setup_logging():
    log.setLevel(logging.INFO)
    if sys.stdout is not None:
        try:
            console = logging.StreamHandler()
            console.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            log.addHandler(console)
        except (OSError, ValueError):
            pass


def acquire_lock():
    try:
        handle = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(handle, str(os.getpid()).encode())
        os.close(handle)
        return True
    except FileExistsError:
        try:
            if time.time() - LOCK_FILE.stat().st_mtime > STALE_LOCK_SECONDS:
                LOCK_FILE.unlink()
                return acquire_lock()
        except OSError:
            pass
        return False


def release_lock():
    try:
        LOCK_FILE.unlink()
    except OSError:
        pass


def signed_headers():
    api_key = os.environ.get("GITFUND_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("请配置 GITFUND_API_KEY")
    ts = round(time.time(), 3)
    ts_str = f"{ts:.3f}".rstrip("0").rstrip(".")
    nonce = random.randint(1000, 1999)
    signature = hashlib.md5(f"{nonce}{ts_str}{api_key}".encode("utf-8")).hexdigest()
    return {
        "X-App-Id": APP_ID,
        "X-Timestamp": ts_str,
        "X-Nonce": str(nonce),
        "X-Version": APP_VERSION,
        "X-Signature": signature,
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "gitfund-monitor/2.0",
    }


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api_get(path):
    request = urllib.request.Request(API_BASE + path, headers=signed_headers())
    with _OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("code") != 200:
        raise RuntimeError(f"接口返回 {payload.get('code')}: {payload.get('message')}")
    return payload.get("data") or []


def fetch_all_activities():
    activities = {}
    offset = 0
    for _ in range(MAX_PAGES):
        page = api_get(f"/api/tasks/list/0/{PAGE_SIZE}/{offset}")
        for item in page:
            activities[item["_id"]] = item
        if len(page) < PAGE_SIZE:
            if not activities:
                raise RuntimeError("活动列表为空，疑似接口异常")
            return activities
        offset += PAGE_SIZE
    log.warning("达到最大分页数 %s，可能漏检部分新活动", MAX_PAGES)
    return activities


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("状态文件损坏，按首次运行处理: %s", exc)
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def load_history():
    if not HISTORY_FILE.exists():
        return []
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("新活动历史损坏，按空处理: %s", exc)
        return []
    return data if isinstance(data, list) else []


def record_history(rows, discovered_at):
    history = load_history()
    seen = {row.get("id") for row in history}
    added = [
        dict(row, discovered_at=discovered_at)
        for row in rows
        if row.get("id") not in seen
    ]
    if not added:
        return
    tmp = HISTORY_FILE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps((added + history)[:HISTORY_LIMIT], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(HISTORY_FILE)


def normalize_state(state):
    if state.get("version") == STATE_VERSION:
        return state
    if state.get("version") == 3 and isinstance(state.get("ids"), list):
        state = dict(state)
        state["version"] = STATE_VERSION
        return state
    snapshots = state.get("snapshots")
    if not isinstance(snapshots, dict):
        return state
    return {
        "version": STATE_VERSION,
        "ids": sorted(snapshots),
        "fail_streak": 0,
        "failure_alerted": False,
        "last_success": state.get("last_success"),
    }


def mail_configured():
    return bool(
        os.environ.get("QQ_EMAIL", "").strip()
        and os.environ.get("QQ_AUTH_CODE", "").strip()
    )


def send_mail(subject, html_body):
    qq_email = os.environ["QQ_EMAIL"].strip()
    auth_code = os.environ["QQ_AUTH_CODE"].strip()
    recipient = os.environ.get("MAIL_TO", "").strip() or qq_email
    message = EmailMessage()
    message["From"] = qq_email
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content("这是 HTML 邮件，请用支持 HTML 的客户端查看。")
    message.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=HTTP_TIMEOUT) as server:
        server.login(qq_email, auth_code)
        server.send_message(message)


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def format_time(iso_value):
    parsed = parse_iso(iso_value)
    if parsed is None:
        return "—" if not iso_value else iso_value
    return parsed.astimezone().strftime("%m-%d %H:%M")


def window_phase(start_iso, end_iso, expires_iso, now):
    """报名阶段：upcoming / open / ended / unknown。"""
    start = parse_iso(start_iso)
    if start is None:
        return "unknown"
    if now < start:
        return "upcoming"
    end = parse_iso(end_iso)
    expires = parse_iso(expires_iso)
    deadline = end if (end and end > start) else None
    if deadline is None and expires and expires > start:
        deadline = expires
    if deadline and now > deadline:
        return "ended"
    return "open"


def row_phase(row, now):
    return window_phase(
        row.get("apply_start"), row.get("apply_end"), row.get("expires_at"), now
    )


def apply_phase(item, now):
    info = item.get("info") or {}
    window = info.get("applyTime") or {}
    return window_phase(
        window.get("start"), window.get("end"), info.get("expiresTime"), now
    )


def phase_label(row):
    phase = row_phase(row, datetime.now().astimezone())
    if phase == "upcoming":
        return f"报名未开始（{format_time(row.get('apply_start'))} 开始）"
    if phase == "open":
        return "报名进行中"
    if phase == "ended":
        return "报名已结束"
    return "报名时间未知"


REWARD_KINDS = (
    ("kol", "KOL奖励"),
    ("fans", "粉丝奖励"),
    ("participant", "参与奖励"),
    ("inviter", "邀请奖励"),
    ("leader", "队长奖励"),
)


def format_money(money):
    if not isinstance(money, dict):
        return ""
    try:
        cents = int(money.get("price"))
    except (TypeError, ValueError):
        return ""
    if cents <= 0:
        return ""
    return f"¥{cents / 100:.2f}".rstrip("0").rstrip(".")


def reward_text(entry):
    if not isinstance(entry, dict):
        return ""
    desc = (entry.get("desc") or "").strip()
    if desc:
        return desc[:80]
    title = (entry.get("title") or "").strip()
    if title:
        return title[:80]
    money = format_money(entry.get("money"))
    if money:
        return money
    if entry.get("goods") or entry.get("rewardType") == 1:
        return "实物奖励"
    return ""


def summarize_rewards(reward, activity_type):
    if not isinstance(reward, dict):
        return []
    rewards = []
    for key, label in REWARD_KINDS:
        if key == "fans" and activity_type == 1:
            label = "开发者奖励"
        value = reward.get(key)
        entries = value if isinstance(value, list) else [value]
        texts = []
        for entry in entries:
            text = reward_text(entry)
            if text and text not in texts:
                texts.append(text)
        if texts:
            rewards.append({"label": label, "text": " / ".join(texts)})
    return rewards


def summarize(item):
    info = item.get("info") or {}
    custom_info = (item.get("custom") or {}).get("info") or {}
    apply_window = info.get("applyTime") or {}
    limit = info.get("limit")
    applied = info.get("apply") or 0
    if limit:
        quota = f"已报名 {applied}/{limit}，剩 {max(limit - applied, 0)}"
    else:
        quota = "不限名额"
    return {
        "id": item.get("_id", ""),
        "title": info.get("title") or "(无标题)",
        "organizer": custom_info.get("name") or "—",
        "window": f"{format_time(apply_window.get('start'))} — {format_time(apply_window.get('end'))}",
        "quota": quota,
        "url": ACTIVITY_URL.format(item.get("_id", "")),
        "description": (info.get("description") or "").strip(),
        "rewards": summarize_rewards(info.get("reward"), item.get("type")),
        "apply_start": apply_window.get("start") or "",
        "apply_end": apply_window.get("end") or "",
        "expires_at": info.get("expiresTime") or "",
        "status": item.get("status"),
    }


def save_activities(activities, checked_at):
    rows = []
    for item in activities.values():
        row = summarize(item)
        row["description"] = row["description"][:ACTIVITY_DESC_LIMIT]
        rows.append(row)
    payload = {"checked_at": checked_at, "rows": rows}
    tmp = ACTIVITIES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(ACTIVITIES_FILE)


def build_email_html(rows, heading="新增活动"):
    cards = []
    for row in rows:
        cards.append(
            f"""
            <div style="border:1px solid #e5e7eb;border-radius:8px;padding:14px;margin:0 0 12px;">
              <a href="{html.escape(row['url'])}"
                 style="font-size:16px;font-weight:600;color:#0f172a;text-decoration:none;">
                {html.escape(row['title'])}
              </a>
              <div style="color:#475569;font-size:13px;margin-top:8px;line-height:1.8;">
                主办方：{html.escape(row['organizer'])}<br>
                报名状态：{html.escape(phase_label(row))}<br>
                报名时间：{html.escape(row['window'])}<br>
                报名情况：{html.escape(row['quota'])}
              </div>
              <div style="color:#64748b;font-size:12px;margin-top:6px;">{html.escape(row['description'])}</div>
            </div>
            """
        )
    return (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Arial,sans-serif;'
        'max-width:680px;margin:0 auto;color:#0f172a;">'
        f"<h3>{html.escape(heading)}</h3>"
        + "".join(cards)
        + '<p style="color:#94a3b8;font-size:12px;">本邮件由本地监控脚本自动发送。</p></div>'
    )


def run_check():
    state = normalize_state(load_state())
    seeded = isinstance(state.get("ids"), list)
    needs_open_baseline = "open_alerted" not in state

    try:
        activities = fetch_all_activities()
    except Exception as exc:
        state["fail_streak"] = int(state.get("fail_streak", 0)) + 1
        log.exception("活动抓取失败（连续 %s 次）", state["fail_streak"])
        if state["fail_streak"] >= FAILURE_ALERT_THRESHOLD and not state.get("failure_alerted"):
            if mail_configured():
                try:
                    send_mail(
                        "[极星会监控] 连续抓取失败",
                        f"<p>监控已连续 {state['fail_streak']} 次抓取失败。</p>"
                        f"<pre>{html.escape(str(exc))}</pre>",
                    )
                    state["failure_alerted"] = True
                except Exception:
                    log.exception("发送失败告警邮件失败")
            else:
                log.warning("连续抓取失败，但邮件未配置，无法发送告警")
        save_state(state)
        return 1

    state["fail_streak"] = 0
    state["failure_alerted"] = False
    now = datetime.now().astimezone()
    now_iso = now.isoformat(timespec="seconds")

    try:
        save_activities(activities, now_iso)
    except OSError:
        log.exception("写入活动快照失败")

    if not seeded:
        state = {
            "version": STATE_VERSION,
            "ids": sorted(activities),
            "open_alerted": sorted(
                iid
                for iid, item in activities.items()
                if apply_phase(item, now) in ("open", "ended")
            ),
            "fail_streak": 0,
            "failure_alerted": False,
            "last_success": now_iso,
        }
        save_state(state)
        log.info("已建立基线：活动 %s 个", len(activities))
        return 0

    known = set(state.get("ids") or [])
    if needs_open_baseline:
        state["open_alerted"] = sorted(
            iid
            for iid, item in activities.items()
            if iid in known and apply_phase(item, now) in ("open", "ended")
        )
        log.info("已建立报名提醒基线：%s 条", len(state["open_alerted"]))
    open_alerted = set(state.get("open_alerted") or [])

    new_ids = [iid for iid in activities if iid not in known]
    if new_ids:
        new_rows = [summarize(activities[iid]) for iid in new_ids]
        log.info("发现新活动：%s 个", len(new_rows))

        try:
            record_history(new_rows, now_iso)
        except OSError:
            log.exception("写入新活动历史失败")

        if not mail_configured():
            save_state(state)
            log.warning("邮件未配置，新活动保留为待提醒")
            return 0

        subject = f"极星会：{len(new_rows)} 个新活动"
        try:
            send_mail(subject, build_email_html(new_rows))
        except Exception:
            log.exception("发送提醒邮件失败，下轮重试")
            save_state(state)
            return 1

        known |= set(activities)
        state["ids"] = sorted(known)
        open_alerted.update(
            iid
            for iid in new_ids
            if apply_phase(activities[iid], now) in ("open", "ended")
        )
        state["open_alerted"] = sorted(open_alerted)
        log.info("已发送提醒邮件：%s", subject)
    else:
        log.info("检查完成：活动 %s 个，无新活动", len(activities))

    opened_ids = [
        iid
        for iid, item in activities.items()
        if iid in known
        and iid not in open_alerted
        and apply_phase(item, now) == "open"
    ]
    if opened_ids:
        opened_rows = [summarize(activities[iid]) for iid in opened_ids]
        if not mail_configured():
            log.warning("%s 个活动开始报名，但邮件未配置，下轮重试", len(opened_rows))
            save_state(state)
            return 0
        subject = f"极星会：{len(opened_rows)} 个活动开始报名"
        try:
            send_mail(subject, build_email_html(opened_rows, heading="开始报名"))
        except Exception:
            log.exception("发送报名开始提醒失败，下轮重试")
            save_state(state)
            return 1
        open_alerted.update(opened_ids)
        state["open_alerted"] = sorted(open_alerted)
        log.info("已发送报名开始提醒：%s", subject)

    state["last_success"] = now_iso
    save_state(state)
    return 0


def main():
    parser = argparse.ArgumentParser(description="极星会活动监控（独立运行版）")
    parser.add_argument("--once", action="store_true", help="只检查一次后退出")
    parser.add_argument("--test-mail", action="store_true", help="发送测试邮件后退出")
    parser.add_argument(
        "--min-interval", type=int, default=MIN_INTERVAL_SECONDS, help="最短检查间隔（秒）"
    )
    parser.add_argument(
        "--max-interval", type=int, default=MAX_INTERVAL_SECONDS, help="最长检查间隔（秒）"
    )
    args = parser.parse_args()

    env_files = load_env()
    setup_logging()

    if args.test_mail:
        if not mail_configured():
            log.error("请先配置 QQ_EMAIL 和 QQ_AUTH_CODE（脚本同目录 .env 或 backend/.env）")
            return 2
        try:
            send_mail(
                "[极星会监控] 测试邮件",
                "<p>SMTP 配置正常，新活动与报名开始提醒会发送到这个邮箱。</p>",
            )
        except Exception:
            log.exception("测试邮件发送失败")
            return 1
        log.info("测试邮件已发送")
        return 0

    if not os.environ.get("GITFUND_API_KEY", "").strip():
        log.error("请配置 GITFUND_API_KEY")
        return 2

    if not mail_configured():
        log.warning("邮件未配置：请在本脚本同目录或 backend/.env 中填写 QQ_EMAIL / QQ_AUTH_CODE")

    if env_files:
        log.info("已加载配置：%s", "，".join(env_files))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.info("数据目录：%s", DATA_DIR)

    if args.once:
        if not acquire_lock():
            log.info("上一轮仍在运行，跳过本次")
            return 0
        try:
            return run_check()
        finally:
            release_lock()

    min_interval = max(args.min_interval, 30)
    max_interval = max(args.max_interval, min_interval)
    log.info("监控已启动，间隔 %s-%s 秒，Ctrl+C 停止", min_interval, max_interval)
    try:
        while True:
            if acquire_lock():
                try:
                    if run_check():
                        log.warning("本轮检查未完全成功，稍后重试")
                except Exception:
                    log.exception("本轮检查出现异常，稍后重试")
                finally:
                    release_lock()
            else:
                log.info("上一轮仍在运行，跳过本次")
            time.sleep(random.uniform(min_interval, max_interval))
    except KeyboardInterrupt:
        log.info("监控已停止")
        return 0


if __name__ == "__main__":
    sys.exit(main())


