"""全功能自检（单账号版）。只读为主，不改任何业务状态。

用法：python scripts\\selfcheck.py
"""

from __future__ import annotations

import importlib
import json
import pathlib
import subprocess
import sys
import time
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAIL: list[str] = []
WARN: list[str] = []


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def bad(msg: str) -> None:
    print(f"  [FAIL] {msg}")
    FAIL.append(msg)


def warn(msg: str) -> None:
    print(f"  [WARN] {msg}")
    WARN.append(msg)


def section(title: str) -> None:
    print(f"\n== {title} ==")


def main() -> int:
    print(f"自检开始 {datetime.now():%Y-%m-%d %H:%M:%S}")

    # ---------- 1. 配置 ----------
    section("配置")
    try:
        from bili import config

        cfg = config.load()
        ok(f"config.toml 解析成功，账号 {cfg.account.name}({cfg.account.uid})")
        ok(f"白名单 admin_uid={cfg.targets.admin_uid}")
        like = cfg.guard.budget.get("like")
        comment = cfg.guard.budget.get("comment")
        ok(
            f"预算 like={getattr(like, 'low', '?')}~{getattr(like, 'high', '?')} "
            f"comment={getattr(comment, 'low', '?')}~{getattr(comment, 'high', '?')}"
        )
        ok(
            "硬上限 "
            + " ".join(f"{k}={v}" for k, v in sorted(cfg.hard_limits.limits.items())[:6])
        )
        ok(f"seed 每天 {cfg.seed.per_day} 条 × {cfg.seed.seconds} 秒")
        ok(f"主循环 {cfg.daemon.main_interval_minutes} 分钟一轮")
    except Exception as exc:
        bad(f"配置加载失败：{exc}")
        return 1

    # ---------- 2. 进程 ----------
    section("进程")
    from bili.guard import _pid_alive

    lock = ROOT / "state" / "run.lock"
    if lock.exists():
        data = json.loads(lock.read_text(encoding="utf-8"))
        pid = int(data.get("pid") or 0)
        if _pid_alive(pid):
            ok(f"daemon pid={pid} 存活，启动于 {data.get('started_at')}")
        else:
            bad(f"daemon pid={pid} 已死（run.lock 未清理）")
    else:
        warn("run.lock 不存在，daemon 未运行")

    sup = ROOT / "state" / "supervisor.json"
    if sup.exists():
        d = json.loads(sup.read_text(encoding="utf-8"))
        age = int(time.time() - float(d.get("at") or 0))
        if _pid_alive(int(d.get("pid") or 0)):
            if age <= 900:
                ok(f"supervisor pid={d['pid']} 存活，心跳 {age} 秒前")
            else:
                warn(f"supervisor 心跳 {age} 秒前（超过 15 分钟）")
        else:
            bad(f"supervisor pid={d.get('pid')} 已死")
    else:
        warn("supervisor.json 不存在，supervisor 未运行")

    # ---------- 3. 登录态 ----------
    section("登录态")
    try:
        from bili.client import Client

        ck = ROOT / "state" / "cookies.json"
        if not ck.exists():
            warn("state/cookies.json 不存在，尚未扫码登录")
        else:
            cookies = json.loads(ck.read_text(encoding="utf-8"))["cookies"]
            client = Client(cookies)
            nav = client.nav()
            if nav.get("isLogin"):
                ok(
                    f"已登录 {nav.get('uname')} mid={nav.get('mid')} "
                    f"level={nav.get('level')} 硬币={nav.get('money')}"
                )
            else:
                bad("cookie 已失效（nav.isLogin=False）")
    except Exception as exc:
        bad(f"登录态检查失败：{exc}")

    # ---------- 4. 模块导入 ----------
    section("模块导入")
    mods = [
        "bili.actions", "bili.at_mentions", "bili.client", "bili.coin_dom",
        "bili.commands", "bili.comment_dom", "bili.context", "bili.diary",
        "bili.dm", "bili.dyn_dom", "bili.feed", "bili.guard",
        "bili.logs", "bili.mailer", "bili.mentions", "bili.mood", "bili.personality", "bili.quiet",
        "bili.recall", "bili.replies", "bili.reply_dom", "bili.seed", "bili.store",
        "bili.video", "bili.voice", "bili.watch_video", "bili.watchdog", "bili.supervisor",
        "brain.attitude", "brain.comment", "brain.commands", "brain.profile", "brain.speak",
        "runner",
    ]
    broken = []
    for name in mods:
        try:
            importlib.import_module(name)
        except Exception as exc:
            broken.append(f"{name}: {exc}")
    if broken:
        for b in broken:
            bad(f"import 失败 {b}")
    else:
        ok(f"{len(mods)} 个模块全部导入成功")

    # ---------- 5. 单元测试 ----------
    section("单元测试")
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
    )
    tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:]
    if proc.returncode == 0:
        ok(tail[0] if tail else "全部通过")
    else:
        bad(f"单元测试失败：{tail}")

    # ---------- 6. 各子系统 ----------
    section("子系统")

    try:
        from bili.video import Video
        from brain import profile

        v = Video(bvid="BV1xx411c7mD", title="t", tags=["示例"])
        r = profile.classify(cfg, v)
        ok(f"打分可用：kind={r['kind']} admin={r['admin_score']:.2f} self={r['self_score']:.2f}")
    except Exception as exc:
        bad(f"打分失败：{exc}")

    try:
        from bili import diary

        n = len(diary.entries(cfg))
        ok(f"日记：今天 {n} 条流水，last_publish={diary.last_publish_at(cfg):.0f}")
    except Exception as exc:
        bad(f"日记模块异常：{exc}")

    try:
        from bili import recall

        hits = recall.recall(cfg, "今天刷到的视频", limit=2)
        ok(f"记忆检索可用，命中 {len(hits)} 条")
    except Exception as exc:
        bad(f"记忆检索异常：{exc}")

    try:
        from bili import quiet

        ok(f"静默概率 {quiet._chance(cfg):.2f}（日上限 {quiet.MAX_PER_DAY}）")
    except Exception as exc:
        bad(f"静默模块异常：{exc}")

    try:
        from bili import mood

        cur = mood.current(cfg)
        ok(f"情绪 score={cur.get('score') if isinstance(cur, dict) else cur}")
    except Exception as exc:
        bad(f"情绪模块异常：{exc}")

    try:
        comments_path = ROOT / "state" / "comments.json"
        data = json.loads(comments_path.read_text(encoding="utf-8")) if comments_path.exists() else {}
        comments = data.get("comments") or {}
        hidden = [r for r, v in comments.items() if int(v.get("state", 0)) not in (0, 1)]
        gone = [r for r, v in comments.items() if int(v.get("state", 0)) == 1]
        ok(f"评论追踪 {len(comments)} 条，隐藏 {len(hidden)}，确认没了的 {len(gone)}")
        if hidden:
            warn(f"有 {len(hidden)} 条评论处于隐藏状态")
    except Exception as exc:
        warn(f"评论可见性数据读不出来：{exc}")

    # ---------- 7. 日报 & 日志 ----------
    section("日报与日志")
    reports_dir = ROOT / "reports"
    reports = sorted(
        p for p in reports_dir.glob("*.md")
        if p.stem[:4].isdigit() and p.stem.count("-") == 2
    ) if reports_dir.exists() else []
    if reports:
        last = reports[-1]
        age_h = (time.time() - last.stat().st_mtime) / 3600
        ok(f"最近一份 {last.name}，{age_h:.1f} 小时前，{last.stat().st_size} 字节")
    else:
        warn("reports 目录里暂无日报")

    log = ROOT / "logs" / "bilipet.log"
    if log.exists():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        errs = [l for l in lines if " ERROR " in l]
        warns = [l for l in lines if " WARNING " in l]
        ok(f"bilipet.log {len(lines)} 行，ERROR {len(errs)}、WARNING {len(warns)}")
    else:
        warn("bilipet.log 不存在")

    # ---------- 汇总 ----------
    print("\n" + "=" * 50)
    if FAIL:
        print(f"自检结束：{len(FAIL)} 项失败，{len(WARN)} 项警告")
        for f in FAIL:
            print(f"  ✗ {f}")
        return 1
    print(f"自检结束：全部通过（{len(WARN)} 项警告）")
    for w in WARN:
        print(f"  ! {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
