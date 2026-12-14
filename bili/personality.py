"""电子宠物个性状态层（单账号开源版）：轻量可持久化记忆与生物钟。

包含五个解耦的小能力（全部零外部依赖、原子写盘、过期自动清理）：
1. 记仇 / 记恩小本本（state/pet_notes.json）：最多 5 条、48h TTL；
2. 生物钟犯困态（circadian_hint）：按时段注入短生理状态标签；
3. 阶段性上头（state/pet_obsession.json）：连续两天高分命中同一新 tag 时临时加权 4 天；
4. 安利反馈闭环（state/recent_shares.json）：记住最近推给管理员的 3 条视频，48h 内接住反馈；
5. 冷落重逢小情绪（state/reunion_seen.json）：沉默 >= 3 天后收到首条私信触发一次性傲娇/委屈提示。
"""

from __future__ import annotations

import random
import re
import time
from datetime import datetime

from bili import config as cfgmod
from bili import guard
from bili.logs import get
from bili.store import atomic_write_json, read_json

log = get("personality")

# ---------------------------------------------------------------- 1. 记仇 / 记恩小本本
MAX_NOTES = 5
DEFAULT_NOTE_TTL = 48 * 3600

_FAT_WORDS = ("胖", "减肥", "肥了", "吃太多", "重了", "圆了")
_PRAISE_WORDS = ("聪明", "真乖", "可爱", "厉害", "谢谢", "辛苦", "太棒", "真棒", "干得好", "爱你", "摸摸")
_TIRED_WORDS = ("好累", "累死", "不想干活", "摸鱼", "困死了", "加班", "熬夜")


def _notes_path(cfg: cfgmod.Config):
    return cfg.paths.state / "pet_notes.json"


def active_notes(cfg: cfgmod.Config, *, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    data = read_json(_notes_path(cfg), {}) or {}
    items = data.get("items") or []
    return [
        it for it in items
        if isinstance(it, dict) and float(it.get("expires_at") or 0) > now and it.get("text")
    ]


def record_note(
    cfg: cfgmod.Config,
    kind: str,
    text: str,
    *,
    ttl_hours: int = 48,
    now: float | None = None,
) -> None:
    body = " ".join((text or "").split())[:100]
    if not body:
        return
    now = time.time() if now is None else now
    items = active_notes(cfg, now=now)
    items = [it for it in items if it.get("text") != body and it.get("kind") != kind]
    items.append({
        "kind": kind,
        "text": body,
        "at": int(now),
        "expires_at": int(now + ttl_hours * 3600),
    })
    items = items[-MAX_NOTES:]
    atomic_write_json(_notes_path(cfg), {"items": items})


def extract_user_notes(cfg: cfgmod.Config, uid: int, user_text: str, *, who: str = "主人") -> list[str]:
    """从白名单私信里捕捉值得记仇/记恩的小事，返回本次新记的 kind 列表。"""
    text = (user_text or "").strip()
    if not text:
        return []
    added: list[str] = []
    if any(w in text for w in _FAT_WORDS):
        record_note(cfg, "grudge_fat", f"{who}前阵子居然说我胖（哼，才不是胖是鲸脂！）")
        added.append("grudge_fat")
    elif any(w in text for w in _PRAISE_WORDS):
        record_note(cfg, "praise", f"刚被{who}夸过，尾巴现在还在悄悄得意")
        added.append("praise")
    if any(w in text for w in _TIRED_WORDS):
        record_note(cfg, "empathy_tired", f"{who}最近好像有点累，想陪着一起摸鱼", ttl_hours=36)
        added.append("empathy_tired")
    return added


def pick_note_hint(
    cfg: cfgmod.Config,
    *,
    chance: float = 0.45,
    rng: random.Random | None = None,
    now: float | None = None,
) -> str:
    """随机抽 1 条未过期的记仇/记恩小本本拼成 prompt 提示；没中或为空则返回空串。"""
    items = active_notes(cfg, now=now)
    if not items:
        return ""
    rng = rng or random
    if rng.random() > chance:
        return ""
    chosen = rng.choice(items)
    return f"你小本本上还记着一件事（顺口带半句就行，别硬扯）：{chosen['text']}"


# ---------------------------------------------------------------- 2. 生物钟犯困态
def circadian_hint(cfg: cfgmod.Config | None = None, *, moment: datetime | None = None) -> str:
    """按时段返回简短的生理状态提示，让早/午/深夜的说话精气神自然变化。"""
    if moment is None:
        moment = guard.now_in(cfg) if cfg is not None else datetime.now()
    hm = moment.hour * 60 + moment.minute
    if 6 * 60 <= hm < 9 * 60 + 30:
        return "现在是清早刚醒：有点迷糊犯困，回复可以短一点、带点懒洋洋的哈欠感。"
    if 13 * 60 <= hm < 17 * 60:
        return "现在是午后犯懒时段：最适合摸鱼发呆，语气慢悠悠、带点惫懒。"
    if hm >= 22 * 60 + 30 or hm < 6 * 60:
        return "现在已经很晚了：有点犯困、话少一点，语气轻软，偶尔冒出一句跳脱的小念头。"
    return ""


# ---------------------------------------------------------------- 3. 阶段性上头（近期沉迷）
OBSESSION_TTL_DAYS = 4
OBSESSION_BONUS = 1.2
_GENERIC_TAGS = frozenset({
    "日常", "搞笑", "生活", "记录", "吐槽", "娱乐", "打卡", "必剪创作",
    "知识", "科普", "分享", "推荐", "vlog", "原创", "合集", "高能", "整活",
    "视频", "哔哩哔哩", "b站", "校园", "学生", "学习", "游戏", "单机游戏",
    "手机游戏", "网络游戏", "音乐", "动画", "二次元", "科技", "数码",
})


def _obsession_path(cfg: cfgmod.Config):
    return cfg.paths.state / "pet_obsession.json"


def _clean_tag(tag: str) -> str:
    t = re.sub(r"\s+", "", (tag or "").strip()).lower()
    if len(t) < 2 or len(t) > 14:
        return ""
    if t in _GENERIC_TAGS or t.isdigit():
        return ""
    return t


def observe_tags(
    cfg: cfgmod.Config,
    tags: list[str] | tuple[str, ...],
    *,
    score: int,
    now: float | None = None,
) -> dict | None:
    """观察高分视频标签；若某个具体标签在近 5 天内跨 >= 2 天出现，晋升为 4 天临时上头词。"""
    if score < 12 or not tags:
        return active_obsession(cfg, now=now)
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    data = read_json(_obsession_path(cfg), {}) or {}
    sightings: dict[str, list[str]] = data.get("sightings") or {}

    cutoff_day = datetime.fromtimestamp(now - 5 * 86400).strftime("%Y-%m-%d")
    cleaned: dict[str, list[str]] = {}
    for k, days in sightings.items():
        if not isinstance(days, list):
            continue
        keep = sorted({str(d) for d in days if str(d) >= cutoff_day})
        if keep:
            cleaned[k] = keep

    display_map: dict[str, str] = data.get("display") or {}
    promoted = data.get("active") if isinstance(data.get("active"), dict) else None
    if promoted and float(promoted.get("expires_at") or 0) <= now:
        promoted = None

    for raw in tags[:8]:
        key = _clean_tag(raw)
        if not key:
            continue
        display_map[key] = raw.strip()
        days = cleaned.setdefault(key, [])
        if today not in days:
            days.append(today)
        if promoted is None and len(days) >= 2:
            promoted = {
                "tag": key,
                "label": display_map.get(key, key),
                "weight": OBSESSION_BONUS,
                "started_at": int(now),
                "expires_at": int(now + OBSESSION_TTL_DAYS * 86400),
            }
            log.info("宠物最近上头了：%s（有效期 %d 天）", promoted["label"], OBSESSION_TTL_DAYS)

    if len(cleaned) > 120:
        for old_k in sorted(cleaned, key=lambda k: cleaned[k][-1])[: len(cleaned) - 120]:
            cleaned.pop(old_k, None)
            display_map.pop(old_k, None)

    atomic_write_json(
        _obsession_path(cfg),
        {"sightings": cleaned, "display": display_map, "active": promoted},
    )
    return promoted


def active_obsession(cfg: cfgmod.Config, *, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    data = read_json(_obsession_path(cfg), {}) or {}
    cur = data.get("active")
    if isinstance(cur, dict) and float(cur.get("expires_at") or 0) > now and cur.get("tag"):
        return cur
    return None


def obsession_hint(cfg: cfgmod.Config, *, now: float | None = None) -> str:
    cur = active_obsession(cfg, now=now)
    if not cur:
        return ""
    return f"你这几天莫名其妙有点上头「{cur.get('label') or cur['tag']}」相关的内容（顺口提一句就行，不必每回都讲）。"


# ---------------------------------------------------------------- 4. 安利反馈闭环
SHARE_TTL = 48 * 3600
MAX_RECENT_SHARES = 3
_BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
_POS_FEEDBACK = (
    "看了", "看完了", "好看", "不错", "笑死", "哈哈", "好笑", "喜欢",
    "收藏了", "点赞了", "三连了", "真香", "有意思", "挺好", "牛", "推荐得不错",
)
_NEG_FEEDBACK = (
    "不好看", "无聊", "太长", "没意思", "不感兴趣", "一般般", "劝退", "不想看", "没看下去",
)


def _shares_path(cfg: cfgmod.Config):
    return cfg.paths.state / "recent_shares.json"


def record_share(
    cfg: cfgmod.Config,
    uid: int,
    bvid: str,
    title: str,
    tags: list[str] | tuple[str, ...] = (),
    *,
    now: float | None = None,
) -> None:
    if not bvid:
        return
    now = time.time() if now is None else now
    data = read_json(_shares_path(cfg), {}) or {}
    bucket = [
        it for it in (data.get(str(uid)) or [])
        if isinstance(it, dict) and now - float(it.get("at") or 0) <= SHARE_TTL and it.get("bvid") != bvid
    ]
    bucket.append({
        "bvid": bvid,
        "title": (title or "")[:60],
        "tags": list(tags)[:5],
        "at": int(now),
        "reacted": False,
    })
    data[str(uid)] = bucket[-MAX_RECENT_SHARES:]
    atomic_write_json(_shares_path(cfg), data)


def match_share_feedback(
    cfg: cfgmod.Config,
    uid: int,
    user_text: str,
    *,
    now: float | None = None,
) -> tuple[dict | None, str]:
    """检测管理员是否在 48h 内反馈了最近安利的视频，返回 (share_item, 'pos'|'neg')。"""
    text = (user_text or "").strip()
    if not text:
        return None, ""
    now = time.time() if now is None else now
    data = read_json(_shares_path(cfg), {}) or {}
    bucket = [
        it for it in (data.get(str(uid)) or [])
        if isinstance(it, dict) and now - float(it.get("at") or 0) <= SHARE_TTL
    ]
    if not bucket:
        return None, ""

    bv_match = _BV_RE.search(text)
    target: dict | None = None
    if bv_match:
        bv = bv_match.group(0)
        for it in reversed(bucket):
            if it.get("bvid") == bv and not it.get("reacted"):
                target = it
                break
        if target is None:
            return None, ""
    else:
        for it in reversed(bucket):
            if not it.get("reacted"):
                target = it
                break
    if target is None:
        return None, ""

    sentiment = ""
    if any(w in text for w in _NEG_FEEDBACK):
        sentiment = "neg"
    elif any(w in text for w in _POS_FEEDBACK):
        sentiment = "pos"
    if not sentiment:
        return None, ""

    target["reacted"] = True
    data[str(uid)] = bucket
    atomic_write_json(_shares_path(cfg), data)
    return target, sentiment


# ---------------------------------------------------------------- 5. 冷落重逢小情绪
def _reunion_path(cfg: cfgmod.Config):
    return cfg.paths.state / "reunion_seen.json"


def check_reunion(
    cfg: cfgmod.Config,
    uid: int,
    silence_days: int,
    *,
    now: float | None = None,
) -> str:
    """沉默 >= 3 天后收到首条白名单私信，触发一次性轻度委屈/傲娇重逢提示。"""
    if silence_days < 3:
        return ""
    today = guard.now_in(cfg).date().isoformat()
    data = read_json(_reunion_path(cfg), {}) or {}
    if data.get(str(uid)) == today:
        return ""
    data[str(uid)] = today
    atomic_write_json(_reunion_path(cfg), data)
    return (
        f"对方已经 {silence_days} 天没来找你说话了，这是重逢第一句："
        "先轻轻委屈或傲娇嘀咕半句（比如居然还记得屏幕里还养着你），然后再正常回正事。"
    )
