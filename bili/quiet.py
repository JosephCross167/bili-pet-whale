"""允许不被秒回的克制静默机制：未发送的消息暂存 outbox，之后顺手补说。

限制得很死：一天最多 3 次、间隔 6 小时、概率 12%（心情差时 +10%）。
只作用于闲聊；白名单指令永远立即执行。
"""

from __future__ import annotations

import json
import random
import time

from bili import config as cfgmod
from bili import guard
from bili.logs import get
from bili.store import atomic_write_json

log = get("quiet")

MAX_PER_DAY = 3
MIN_GAP_SECONDS = 6 * 3600
BASE_CHANCE = 0.12
LOW_MOOD_BONUS = 0.10
MAX_OUTBOX = 200


def _state_path(cfg: cfgmod.Config):
    return cfg.paths.state / "quiet.json"


def _outbox_path(cfg: cfgmod.Config):
    return cfg.paths.state / "outbox.jsonl"


def _load(cfg: cfgmod.Config) -> dict:
    try:
        data = json.loads(_state_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    today = f"{guard.now_in(cfg):%Y-%m-%d}"
    if data.get("date") != today:
        data = {"date": today, "count": 0, "last_at": 0}
    return data


def _save(cfg: cfgmod.Config, data: dict) -> None:
    try:
        atomic_write_json(_state_path(cfg), data)
    except OSError as exc:
        log.warning("写沉默状态失败：%s", exc)


def _chance(cfg: cfgmod.Config) -> float:
    try:
        from bili import mood

        cur = mood.current(cfg)
        raw = cur.get("score") if isinstance(cur, dict) else cur
        score = float(50.0 if raw is None else raw)
    except Exception:  # noqa: BLE001
        score = 50.0
    return BASE_CHANCE + (LOW_MOOD_BONUS if score < 45 else 0.0)


def should_stay_quiet(cfg: cfgmod.Config, *, uid: int, rng: random.Random | None = None) -> bool:
    """这一条先不回吗？只对白名单闲聊，且受日上限和间隔约束。"""
    if not cfg.speak.enabled:
        return False
    data = _load(cfg)
    if int(data.get("count") or 0) >= MAX_PER_DAY:
        return False
    if time.time() - float(data.get("last_at") or 0) < MIN_GAP_SECONDS:
        return False
    rng = rng or random
    return rng.random() < _chance(cfg)


def remember(cfg: cfgmod.Config, *, uid: int, text: str, reason: str = "quiet") -> None:
    """记一条「这次没回」：存下对方说的话，下次真开口时还能接上。"""
    text = " ".join((text or "").split())[:200]
    if not text:
        return
    data = _load(cfg)
    data["count"] = int(data.get("count") or 0) + 1
    data["last_at"] = int(time.time())
    _save(cfg, data)
    item = {"at": int(time.time()), "uid": int(uid), "text": text, "reason": reason}
    try:
        outbox = _outbox_path(cfg)
        outbox.parent.mkdir(parents=True, exist_ok=True)
        with outbox.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("outbox 没写进去：%s", exc)
    log.info("这次先不回 uid=%s（第 %s 次），想说的话记进 outbox", uid, data["count"])


def pending(cfg: cfgmod.Config, uid: int | None = None, *, limit: int = 20) -> list[dict]:
    path = _outbox_path(cfg)
    if not path.exists():
        return []
    out: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if uid is not None and int(item.get("uid") or 0) != int(uid):
                continue
            out.append(item)
    except OSError:
        return []
    return out[-limit:]


def take(cfg: cfgmod.Config, uid: int) -> dict | None:
    """取一条还没补上的，并从 outbox 里删掉。"""
    path = _outbox_path(cfg)
    if not path.exists():
        return None
    try:
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except OSError:
        return None
    keep: list[str] = []
    picked: dict | None = None
    for raw in lines:
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if picked is None and int(item.get("uid") or 0) == int(uid):
            picked = item
            continue
        keep.append(raw)
    if picked is None:
        return None
    try:
        body = "\n".join(keep[-MAX_OUTBOX:])
        path.write_text(body + ("\n" if body else ""), encoding="utf-8")
    except OSError as exc:
        log.warning("outbox 回写失败：%s", exc)
    return picked
