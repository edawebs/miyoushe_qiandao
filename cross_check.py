#!/usr/bin/env python3
"""
跨仓库健康巡检（"第五层 · 跨仓库版"）

为什么需要它
------------
2026-10-15 / 10-16，贴吧仓库（tieba-signin）连续两天零运行。根因不在代码：
该仓库是从别人仓库 Fork 来的，GitHub 会周期性清理 Fork 仓库上的工作流
以节省算力。被清理后 ——
  · 定时任务不跑
  · 手动/API 触发被拒（422 Actions has been disabled）
  · **任何内置看门狗也跑不起来**，所以全程静默、零告警
这就是"静默失效"：仓库自己监控自己，一旦整体停摆就彻底没人报信。

本脚本住在**非 Fork 的米游社仓库**里，从外部核验其余仓库，专门兜住这类场景。

v2 修复（2026-11-13）：改用「滑动时间窗」判据，消除误报
--------------------------------------------------------
v1 用「状态文件 date 是否 == 运行当天的自然日」判断。但 GitHub schedule 是
best-effort，实测延迟 6～9 小时：名义 21:30 的巡检常被拖到**次日凌晨 4～5 点**。
此时当天签到（08:17 起）根本还没开始，状态文件停留在昨天完全正常，v1 却
天天判定"贴吧没签 / 米游社森空岛今天零运行"→ 连发假告警，真事故被淹没。
v2 改为判断「距上一次成功信号是否已超过 MAX_GAP_HOURS 小时」，与巡检实际
在几点运行、是否跨天完全无关，因此不会再误报。

核验方式
--------
1) 贴吧（权威信号）
   读取仓库内被工作流提交的状态文件 cache/signin-status.json，用其中的
   time 时间戳算距上次成功签到多久；超过阈值即判定疑似停摆。
   该文件只有真正签完才会更新，因此是最可信的信号。

2) 米游社 / 森空岛（辅助信号）
   查询最近 MAX_GAP_HOURS 小时内是否有成功的 workflow run（公开 API，无需鉴权）。
   取不到（限流、网络抖动）只记录为提示、**不告警**，避免误报。

使用
----
  python cross_check.py              # 正常巡检，仅异常时发邮件并以非零码退出
  python cross_check.py --self-test  # 自检：强制发一封测试告警，验证邮件通道

告警邮件沿用本项目既有 SMTP 约定（SMTP_HOST/PORT/USER/PASSWORD/TO）。
"""

import json
import os
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText

import requests

CST = timezone(timedelta(hours=8))
OWNER = "edawebs"
TIMEOUT = 20

# 距上次成功签到/成功运行超过此小时数即视为异常。
# 正常节奏是每天签到一次（约 24h）；GitHub 实测延迟 6～9h，故取 32h 留足冗余。
# 超过 32h 没签 = 至少漏了一整天 = 真事故，此时告警不再有补救窗口损失
# （这类"整体停摆"本就只能人工恢复，晚几小时发现不影响处置）。
MAX_GAP_HOURS = 32

# 贴吧状态文件（工作流每次签完都会提交）
# 多源兜底：任一源可达即可，避免 CDN / 单点网络抖动造成误报或漏报。
TIEBA_STATUS_SOURCES = [
    # 1) GitHub Contents API（最权威，public 仓库匿名可读）
    f"https://api.github.com/repos/{OWNER}/tieba-signin/contents/cache/signin-status.json?ref=master",
    # 2) raw 直链
    f"https://raw.githubusercontent.com/{OWNER}/tieba-signin/master/cache/signin-status.json",
    # 3) jsDelivr CDN 镜像
    f"https://cdn.jsdelivr.net/gh/{OWNER}/tieba-signin@master/cache/signin-status.json",
]

# 借助运行记录核验的仓库：(仓库名, 显示名)
RUN_TARGETS = [
    ("miyoushe_qiandao", "米游社"),
    ("skland-checkin", "森空岛"),
]


def now_cst() -> datetime:
    """当前北京时间。判断"今天"必须用北京时间，与各仓库脚本保持一致。"""
    return datetime.now(CST)


def status_dt(data):
    """从状态文件取出北京时间的时间戳；优先 time，回退 date 的当天 00:00。"""
    t = (data.get("time") or "").strip()
    if t:
        try:
            return datetime.strptime(t[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
        except ValueError:
            pass
    d = (data.get("date") or "").strip()
    if d:
        try:
            return datetime.strptime(d[:10], "%Y-%m-%d").replace(tzinfo=CST)
        except ValueError:
            pass
    return None


def utc_to_cst(iso: str):
    """把 GitHub 的 UTC 时间串转成北京时间 datetime。"""
    try:
        dt = datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.astimezone(CST)
    except (ValueError, TypeError):
        return None


def hours_since(dt, now: datetime):
    """距今多少小时；无法解析返回 None。"""
    if dt is None:
        return None
    return (now - dt).total_seconds() / 3600.0


def _parse_status_payload(raw_json, from_api: bool):
    """把响应解析成状态字典。Contents API 返回 base64，raw/CDN 返回原文件。"""
    obj = raw_json
    if from_api and isinstance(obj, dict) and "content" in obj:
        import base64
        obj = json.loads(base64.b64decode(obj["content"]).decode("utf-8"))
    if not isinstance(obj, dict) or "date" not in obj:
        return None
    return obj


def check_tieba(now: datetime):
    """返回 (问题, 提示)，二者至少一个为 None。

    重要：三个源全部读不到时只记「提示」不告警 —— 那更可能是巡检自身的
    网络问题，而不是贴吧停摆。真正的告警只基于「确实读到了状态文件、
    且距上次签到超过阈值」这一硬证据，避免网络抖动造成的狼来了。
    """
    errors = []
    for i, url in enumerate(TIEBA_STATUS_SOURCES):
        sep = "&" if "?" in url else "?"
        try:
            r = requests.get(f"{url}{sep}t={int(now.timestamp())}", timeout=TIMEOUT,
                             headers={"Accept": "application/vnd.github+json",
                                      "Cache-Control": "no-cache"})
        except requests.RequestException as e:
            errors.append(f"源{i+1}:{type(e).__name__}")
            continue
        if r.status_code != 200:
            errors.append(f"源{i+1}:HTTP{r.status_code}")
            continue
        try:
            data = _parse_status_payload(r.json(), from_api=(i == 0))
        except (ValueError, KeyError):
            errors.append(f"源{i+1}:解析失败")
            continue
        if data is None:
            errors.append(f"源{i+1}:格式异常")
            continue

        date = (data.get("date") or "").strip()
        gap = hours_since(status_dt(data), now)
        if gap is None:
            return f"贴吧：状态文件缺少有效时间（date={date or '未知'}）", None
        if gap < -1:
            return None, None  # 状态时间戳在未来（时钟偏差），正常
        if gap > MAX_GAP_HOURS:
            counters = ""
            if data.get("total") is not None:
                counters = (f"，上次成绩 成功{data.get('success')}/失败{data.get('fail')}"
                            f"/共{data.get('total')}")
            return (f"贴吧：距上次成功签到已 {gap:.1f} 小时（状态停在 {date or '未知'}），"
                    f"超过 {MAX_GAP_HOURS} 小时阈值，疑似停摆{counters}"), None
        return None, None  # 读到了、且在阈值内 → 正常

    # 三个源全失败：只提示，不告警
    return None, f"贴吧：状态文件三个源均读取失败（{', '.join(errors)}），本次无法核验"


def check_runs(repo: str, disp: str, now: datetime):
    """返回 (问题, 提示)，二者至少一个为 None。"""
    url = f"https://api.github.com/repos/{OWNER}/{repo}/actions/runs?per_page=40"
    try:
        r = requests.get(url, timeout=TIMEOUT,
                         headers={"Accept": "application/vnd.github+json"})
    except requests.RequestException as e:
        return None, f"{disp}：运行情况无法核验（{type(e).__name__}）"
    if r.status_code != 200:
        return None, f"{disp}：运行情况无法核验（HTTP {r.status_code}，可能接口限流）"

    runs = r.json().get("workflow_runs", [])
    for x in runs:
        if x.get("conclusion") != "success":
            continue
        h = hours_since(utc_to_cst(x.get("created_at", "")), now)
        if h is not None and -1 <= h <= MAX_GAP_HOURS:
            return None, None
    return f"{disp}：最近 {MAX_GAP_HOURS} 小时内没有成功运行", None


def send_mail(subject: str, body: str) -> bool:
    host = os.environ.get("SMTP_HOST", "smtp.qq.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASSWORD", "")
    to_list = [x.strip() for x in (os.environ.get("SMTP_TO", "") or user).split(",") if x.strip()]

    if not (user and password and to_list):
        print("SMTP 配置不完整，跳过邮件发送")
        return False

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to_list)
    try:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            server.login(user, password)
            server.sendmail(user, to_list, msg.as_string())
        print("告警邮件已发送 →", ", ".join(to_list))
        return True
    except Exception as e:  # noqa: BLE001
        print("邮件发送失败：", e)
        return False


def build_body(issues, notes, stamp: str, today: str) -> str:
    lines = [
        "【签到系统 · 跨仓库巡检告警】",
        f"检查时间：{stamp}（北京时间）",
        f"判据：距上次成功信号超过 {MAX_GAP_HOURS} 小时（与巡检实际几点运行无关）",
        "",
        "发现问题：",
    ]
    lines += [f"  ✗ {i}" for i in issues]
    if notes:
        lines += ["", "补充提示（不影响判定）："]
        lines += [f"  · {n}" for n in notes]
    lines += [
        "",
        "常见原因与处置：",
        "  1. 仓库是 Fork —— GitHub 会清理 Fork 上的工作流，表现为突然零运行。",
        "     处置：打开该仓库的 Actions 页，点绿色按钮",
        "     「I understand my workflows, go ahead and re-enable them」。",
        "  2. 定时任务被平台丢弃或延迟数小时 —— 通常下一周期自愈；",
        "     本判据已容忍最长 32 小时，触发告警说明至少漏了一整天，需处理。",
        "  3. 凭据失效 —— 检查该仓库 Secrets（贴吧 BDUSS/PTOKEN；米游社/森空岛 Cookie）。",
        "",
        f"贴吧仓库：https://github.com/{OWNER}/tieba-signin/actions",
        f"米游社仓库：https://github.com/{OWNER}/miyoushe_qiandao/actions",
        f"森空岛仓库：https://github.com/{OWNER}/skland-checkin/actions",
        "",
        "本节告警由米游社仓库的 cross_check.py 发出（跨仓库巡检）。",
    ]
    return "\n".join(lines)


def main() -> int:
    now = now_cst()
    today = now.strftime("%Y-%m-%d")
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    self_test = "--self-test" in sys.argv

    issues, notes = [], []

    if self_test:
        issues.append("（这是自检测试产生的假告警，可忽略；收到即代表告警通道正常）")
    else:
        # 1) 贴吧：权威信号
        issue, note = check_tieba(now)
        if issue:
            issues.append(issue)
        if note:
            notes.append(note)
        # 2) 米游社 / 森空岛：辅助信号（取不到不算故障）
        for repo, disp in RUN_TARGETS:
            issue, note = check_runs(repo, disp, now)
            if issue:
                issues.append(issue)
            if note:
                notes.append(note)

    if not issues:
        print(f"[{stamp}] 巡检正常：贴吧状态在 {MAX_GAP_HOURS} 小时内已更新，"
              f"米游社/森空岛近期均有成功运行。")
        for n in notes:
            print("  提示：" + n)
        return 0

    body = build_body(issues, notes, stamp, today)
    print(body)
    prefix = "🧪 [自检]" if self_test else "🚨 [跨仓库巡检]"
    sent = send_mail(f"{prefix} 签到异常 {today}", body)
    if self_test:
        # 自检的唯一目的就是验证邮件通道，发不出去必须报错，否则自检形同虚设
        return 0 if sent else 1
    # 异常时非零退出，让 run 在 Actions 页面标红，多一重可见性
    return 1


if __name__ == "__main__":
    sys.exit(main())
