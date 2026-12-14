"""「指定 @ 某人」的任务队列。

规则：
  - 只有白名单管理员能下指令，且**必须给 UID**（只给昵称不执行，防止 @ 错人）
  - 一条指令可以带**一批人**：最多 10 个，一条评论里一次 @ 完（不连发多条）
  - 每条授权**只用一次**，24 小时过期
  - 每天最多 10 批
  - 被 @ 的人**不进白名单**（不能给它发私信），也不会被主动搭讪
  - 同一个 (bvid, uid) 12 小时内不重复 @，防止重复骚扰

存在 state/mention_tasks.json。旧格式（单个 `uid`）读进来会自动转成 `targets`。
"""

from __future__ import annotations

import time
import uuid

from . import config as cfgmod
from .client import API, BiliError, Client
from .logs import get
from .store import atomic_write_json, read_json

log = get("mentions")

TTL_SECONDS = 24 * 3600
MAX_BATCHES_PER_DAY = 10
MAX_PER_BATCH = 10
DEDUPE_SECONDS = 12 * 3600


def _path(cfg: cfgmod.Config):
    return cfg.paths.state / "mention_tasks.json"


def _normalize(task: dict) -> dict:
    """老任务只有 `uid`/`name`，补成 `targets` 列表。"""
    if not task.get("targets"):
        uid = int(task.get("uid", 0) or 0)
        task["targets"] = [{"uid": uid, "name": task.get("name") or str(uid)}] if uid else []
    task.setdefault("phrase", "")
    task.setdefault("id", f"t{int(task.get('expires_at', 0))}-{task.get('uid', 0)}")
    return task


def _load_all(cfg: cfgmod.Config) -> list[dict]:
    data = read_json(_path(cfg), {}) or {}
    return [_normalize(t) for t in (data.get("tasks") or [])]


def _load(cfg: cfgmod.Config) -> list[dict]:
    return [t for t in _load_all(cfg) if not t.get("used")]


def _save(cfg: cfgmod.Config, tasks: list[dict]) -> None:
    atomic_write_json(_path(cfg), {"tasks": tasks[-50:]})


def name_of(client: Client, uid: int) -> str:
    """从卡片接口取昵称；取不到说明 UID 不对，不允许 @。"""
    try:
        payload = client.get_payload(f"{API}/x/web-interface/card", {"mid": uid})
    except BiliError as exc:
        log.warning("查 UID %s 失败：%s", uid, exc)
        return ""
    card = (payload.get("data") or {}).get("card") or {}
    return str(card.get("name") or "")


def resolve(client: Client, uids: list[int]) -> tuple[list[dict], list[int]]:
    """把 uid 列表解析成 {uid, name}，顺手剔掉查不到的。返回 (targets, bad)。"""
    targets: list[dict] = []
    bad: list[int] = []
    for uid in uids:
        if uid <= 0:
            continue
        name = name_of(client, uid)
        if not name:
            bad.append(uid)
            continue
        if any(t["uid"] == uid for t in targets):
            continue
        targets.append({"uid": uid, "name": name})
    return targets, bad


def add(
    client: Client,
    cfg: cfgmod.Config,
    *,
    uids: list[int] | None = None,
    target_uid: int | None = None,
    from_uid: int,
    bvid: str = "",
    phrase: str = "",
) -> tuple[bool, str]:
    """下一条 @ 授权。**必须指定视频**，否则不知道在哪 @。"""
    if uids is None and target_uid is not None:
        uids = [target_uid]
    if not uids:
        return False, "UID 看起来不对，再发一次完整的数字给我。"
    if not bvid:
        return False, "在哪条视频下面 @ 呀？把 BV 号也发给我。"

    # 校验视频存在
    try:
        video = client.get_payload(f"{API}/x/web-interface/view", {"bvid": bvid})
        title = ((video.get("data") or {}).get("title") or "")[:30]
    except BiliError as exc:
        log.warning("校验视频 %s 失败：%s", bvid, exc)
        return False, f"这个 BV 号我没查到（{bvid}），是不是抄错了？"

    targets, bad = resolve(client, uids)
    if not targets:
        return False, "这几个人我一个都没查到，UID 是不是抄错了？"

    tasks = _load_all(cfg)
    now = int(time.time())
    today = time.strftime("%Y-%m-%d")
    todays = [t for t in tasks if str(t.get("added_at", ""))[:10] == today]
    if len(todays) >= MAX_BATCHES_PER_DAY:
        return False, f"今天已经存了 {MAX_BATCHES_PER_DAY} 批 @ 指令了，明天再说吧。"

    # 幂等：同视频同人 12 小时内不重复 @
    recent: set[tuple[str, int]] = set()
    for task in tasks:
        if now - int(task.get("saved_ts", 0) or 0) > DEDUPE_SECONDS:
            continue
        for target in task.get("targets") or []:
            recent.add((str(task.get("bvid", "")), int(target.get("uid", 0))))
    fresh = [t for t in targets if (bvid, t["uid"]) not in recent]
    skipped = len(targets) - len(fresh)
    if not fresh:
        return False, "这几个人刚 @ 过，12 小时内不再重复了。"
    if len(fresh) > MAX_PER_BATCH:
        fresh = fresh[:MAX_PER_BATCH]

    task = {
        "id": uuid.uuid4().hex[:8],
        "bvid": bvid,
        "video_title": title,
        "phrase": phrase or "",
        "from_uid": from_uid,
        "targets": fresh,
        "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "saved_ts": now,
        "expires_at": now + TTL_SECONDS,
        "used": False,
    }
    tasks.append(task)
    _save(cfg, tasks)
    names = "、".join(t["name"] for t in fresh)
    log.info("记下 @ 指令：%s 由 %s 下达", names, from_uid)
    tail = f"（{skipped} 个刚 @ 过，跳过）" if skipped else ""
    bad_note = f"；查不到：{'、'.join(str(u) for u in bad)}" if bad else ""
    return True, f"记住啦～会在《{title}》下面 @ {names}{tail}{bad_note}，只用一次，24 小时内有效。"


def consume(cfg: cfgmod.Config) -> dict | None:
    """取一条还没过期的授权，并标记为已用。"""
    now = int(time.time())
    tasks = _load(cfg)
    alive = [t for t in tasks if int(t.get("expires_at", 0)) > now]
    expired = len(tasks) - len(alive)
    if expired:
        log.info("丢弃 %s 条过期 @ 指令", expired)

    if not alive:
        _save(cfg, alive)
        return None

    task = alive.pop(0)
    task["used"] = True
    _save(cfg, alive)
    return task


def pending_count(cfg: cfgmod.Config) -> int:
    now = int(time.time())
    return sum(1 for t in _load(cfg) if int(t.get("expires_at", 0)) > now)
