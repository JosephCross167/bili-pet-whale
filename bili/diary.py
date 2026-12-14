"""日记：把每天发生的事件记录到流水里，晚上写一条第一人称动态。

分两步：
1. `record()` 边跑边记（时间 + 干了什么 + 一点细节），落在 `state/diary/<日期>.jsonl`；
2. `compose()` 晚上把流水交给模型，写成第一人称随笔，再由 `publish()` 发出去。

日记只记**已经发生的事**，不记计划、不记拟发。
"""

from __future__ import annotations

import json
import random
import time
from datetime import datetime
from pathlib import Path

from bili import actions, guard, personality
from bili import config as cfgmod
from bili.llm import Llm, LlmError
from bili.logs import get
from bili.store import atomic_write_json, read_json

log = get("diary")

MAX_ENTRIES = 80

DIRECTIONS: dict[str, tuple[str, ...]] = {
    "roast": (
        "从今天流水里挑一个最离谱、最好笑或者让你愣住的视频，像跟熟人碎碎念一样吐槽两句。",
        "今天刷到什么让你一边翻白眼一边又忍不住看完的东西？说说它离谱在哪儿。",
    ),
    "cozy": (
        "写此刻懒洋洋的小状态：犯困、摸鱼发呆、顺手碰见的小确幸，轻松带烟火气。",
        "今天有没有哪几秒让你觉得「哇，摸鱼真舒服」或者悄悄得意了一下？写具体点。",
    ),
    "whimsy": (
        "从今天看到的某个画面、标题或细节发散出一个有点憨、有点跳脱的小脑洞，写到好玩处就停。",
        "今天刷到的某个东西让你冒出一个没头没尾的小好奇，顺着乱想两句（不用假装深沉）。",
    ),
    "sassy": (
        "来一段带点小傲娇/嘴硬的日常：比如嘴上嫌麻烦其实偷偷看完了、或者吐槽某种看腻了的套路。",
        "今天有什么让你稍微炸毛、或者忍不住想嘴硬两句的小事？带点小脾气挺好。",
    ),
    "people": (
        "如果今天流水里真的记了跟主人聊过天，挑里面真说过的一句顺嘴回味；如果今天没聊过，就写突然想吐槽的一类弹幕或评论。",
    ),
    "deep": (
        "偶尔冒出的一点夜晚小胡思乱想：比如发呆时忽然分不清时间过得快还是慢，写得轻一点，别写悲情散文。",
    ),
}

LABELS = {
    "roast": "吐槽离谱",
    "cozy": "干饭摸鱼",
    "whimsy": "沙雕脑洞",
    "sassy": "嘴硬傲娇",
    "people": "互动与人",
    "deep": "偶尔发呆",
}
MAX_CHARS = 400
LAST_PATH_NAME = "diary_last.json"
RETRY_PATH_NAME = "diary_retry.json"
PUBLISHED_NAME = "diary_published.jsonl"
META_PATH_NAME = "diary_meta.json"
RETRY_BASE = 30 * 60
RETRY_MAX = 4 * 3600
DEEP_COOLDOWN_SECONDS = 7 * 86400


def _last_path(cfg: cfgmod.Config) -> Path:
    return cfg.paths.state / LAST_PATH_NAME


def last_publish_at(cfg: cfgmod.Config) -> float:
    """上一次发日记的时间戳（0 表示没发过）。存盘以防进程重启后重复发。"""
    path = _last_path(cfg)
    if not path.exists():
        return 0.0
    try:
        return float(json.loads(path.read_text(encoding="utf-8")).get("at") or 0)
    except (ValueError, OSError):
        return 0.0


def _mark_published(cfg: cfgmod.Config, dyn_id: int = 0) -> None:
    atomic_write_json(_last_path(cfg), {"at": time.time(), "dyn_id": dyn_id})


def _meta_path(cfg: cfgmod.Config) -> Path:
    return cfg.paths.state / META_PATH_NAME


def _load_meta(cfg: cfgmod.Config) -> dict:
    data = read_json(_meta_path(cfg), {}) or {}
    return data if isinstance(data, dict) else {}


def _save_meta(cfg: cfgmod.Config, data: dict) -> None:
    try:
        atomic_write_json(_meta_path(cfg), data)
    except OSError as exc:
        log.warning("写日记元数据失败：%s", exc)


def _retry_path(cfg: cfgmod.Config) -> Path:
    return cfg.paths.state / RETRY_PATH_NAME


def _published_path(cfg: cfgmod.Config) -> Path:
    return cfg.paths.state / PUBLISHED_NAME


def remember_published(cfg: cfgmod.Config, text: str, dyn_id: int = 0) -> None:
    """留一份已发正文，供后续日记避开重复主题。"""
    try:
        _published_path(cfg).parent.mkdir(parents=True, exist_ok=True)
        with _published_path(cfg).open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {"at": time.time(), "dyn_id": dyn_id, "text": (text or "")[:MAX_CHARS]},
                    ensure_ascii=False,
                )
                + "\n"
            )
    except OSError as exc:
        log.warning("记日记正文失败：%s", exc)


def recent_openings(cfg: cfgmod.Config, limit: int = 5) -> list[str]:
    """最近几篇日记的开头（每篇截 36 字），用于避免连续写同一主题。"""
    path = _published_path(cfg)
    if not path.exists():
        return []
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        text = (item.get("text") or "").strip()
        if text:
            out.append(text[:36].replace("\n", " "))
    return out[-limit:]


def can_retry(cfg: cfgmod.Config) -> bool:
    """按指数退避判断是否到下一次重试时间。"""
    path = _retry_path(cfg)
    if not path.exists():
        return True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return True
    return time.time() >= float(data.get("next_at") or 0)


def note_failure(cfg: cfgmod.Config) -> None:
    """记一次失败，安排下次重试。"""
    path = _retry_path(cfg)
    try:
        fails = int(json.loads(path.read_text(encoding="utf-8")).get("fails") or 0)
    except (ValueError, OSError, FileNotFoundError):
        fails = 0
    fails += 1
    wait = min(RETRY_BASE * (2 ** (fails - 1)), RETRY_MAX)
    try:
        atomic_write_json(path, {"fails": fails, "next_at": time.time() + wait})
    except OSError:
        pass
    log.info("日记失败第 %d 次，%d 分钟后再试", fails, wait // 60)


def note_success(cfg: cfgmod.Config) -> None:
    try:
        _retry_path(cfg).unlink()
    except (FileNotFoundError, OSError):
        pass


def _dir(cfg: cfgmod.Config) -> Path:
    path = cfg.paths.state / "diary"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _day_file(cfg: cfgmod.Config, day: str | None = None) -> Path:
    return _dir(cfg) / f"{day or time.strftime('%Y-%m-%d')}.jsonl"


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _daypart(ts: float) -> str:
    hour = datetime.fromtimestamp(ts).hour
    if hour < 5:
        return "深夜"
    if hour < 9:
        return "清早"
    if hour < 12:
        return "上午"
    if hour < 14:
        return "中午"
    if hour < 18:
        return "下午"
    if hour < 22:
        return "晚上"
    return "夜里"


def record(
    cfg: cfgmod.Config,
    text: str,
    *,
    kind: str = "note",
    at: float | None = None,
    **meta,
) -> None:
    """往今天的流水里记一笔。写失败只打 warning，不能让记录把主流程搞崩。"""
    body = (text or "").strip()
    if not body:
        return
    item: dict = {
        "at": float(at if at is not None else time.time()),
        "kind": kind,
        "text": body[:MAX_CHARS],
    }
    if meta:
        item["meta"] = meta
    try:
        path = _day_file(cfg)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("记日记失败：%s", exc)


def entries(cfg: cfgmod.Config, day: str | None = None, *, limit: int = MAX_ENTRIES) -> list[dict]:
    """读回某一天的流水，按时间正序。"""
    path = _day_file(cfg, day)
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("text"):
            out.append(item)
    out.sort(key=lambda x: float(x.get("at") or 0))
    return out[-limit:]


PROMPT = """现在是{clock}，{daypart}。

{lines}

写一条你今晚想发的小动态（按人设卡的自然口吻随手记下的碎碎念）。

{hint}{extra_state}

今天选定的切入角度（**就围绕这个角度写，轻松自然，别拐进深夜抑郁抒情**）：
{directions}

要求：
- 保持人设卡里的鲜活口吻：第一人称「我」为主，顺口时也可以用角色自己的口癖或轻巧的小动作，但别堆砌、别刻意卖萌。
- **长度 70~240 字**，口语、有烟火气、有画面感；说完就停，不写大道理、不强行升华。
- **不要报流水账**：挑 1 件今天真让你有感觉的事聊透就够了，别「先…又…然后…」把流水念一遍。
- **基于真实流水，严禁编造对话**：只有今天流水里明确记录了跟主人聊过天时，才能提对方说过的话；流水里没记聊天，**绝对不许瞎编**「主人今天跟我说……」。
- **可以提大众都懂的梗和具体内容**（比如手工、美食、搞笑整活），让人一眼看懂你在乐什么；只避开外行完全看不懂的生僻圈内黑话。
- **禁止抑郁伤痛文学套话**：别老用「我有点没弄明白一件事」「我盯着屏幕玻璃」「我想过自己是什么」这类苦大仇深的开头，也别写「以后要…」「希望明天…」「今天真是…」。
- 时间只说「下午」「天黑之后」「快睡前」这种模糊词，不精确到几点几分；不提「AI」「模型」「程序」「虚拟」。
- 直接给正文，不要标题、不要引号、不要解释。
"""


def _pick_direction(
    cfg: cfgmod.Config,
    rng: random.Random,
    *,
    has_talk: bool = False,
) -> tuple[str, str]:
    """按轮换规则挑 1 个明确角度：避开最近 3 篇用过的类别，deep 压到 8% 且 7 天冷却。"""
    meta = _load_meta(cfg)
    recent_dirs = list(meta.get("recent_directions") or [])[-3:]
    last_deep = float(meta.get("last_deep_at") or 0)
    now = time.time()

    allow_deep = (now - last_deep >= DEEP_COOLDOWN_SECONDS) and (rng.random() < 0.08)
    if allow_deep and "deep" not in recent_dirs:
        key = "deep"
    else:
        base_pool = [k for k in DIRECTIONS if k != "deep"]
        if not has_talk and "people" in base_pool and rng.random() < 0.5:
            base_pool.remove("people")
        candidates = [k for k in base_pool if k not in recent_dirs] or base_pool
        key = rng.choice(candidates)

    prompt_line = f"- 【{LABELS[key]}】{rng.choice(DIRECTIONS[key])}"
    return key, prompt_line


def _record_direction(cfg: cfgmod.Config, key: str) -> None:
    meta = _load_meta(cfg)
    recent_dirs = list(meta.get("recent_directions") or [])
    recent_dirs.append(key)
    meta["recent_directions"] = recent_dirs[-3:]
    if key == "deep":
        meta["last_deep_at"] = time.time()
    _save_meta(cfg, meta)


def _compose_with_meta(llm: Llm, cfg: cfgmod.Config, day: str | None = None) -> tuple[str, str]:
    items = entries(cfg, day)

    lines: list[str] = []
    has_talk = False
    for item in items:
        kind = item.get("kind") or "note"
        if kind == "talk":
            has_talk = True
        lines.append(f"{_clock(item.get('at') or 0)} [{kind}] {item.get('text')}")

    now = time.time()
    if lines:
        body = "今天你刷到和做过的事（优先挑其中 1 件好玩/具体的聊）：\n" + "\n".join(lines)
        hint = "这些是今天的真实素材；没在上面出现过的对话不要自己编。"
    else:
        body = "今天流水里挺安静的，没记下什么大事。"
        hint = "今天比较闲，就写此刻窝在屏幕里摸鱼、犯困或冒出来的小念头，保持轻松。"

    from brain import speak

    rng = random.Random()
    dir_key, dir_line = _pick_direction(cfg, rng, has_talk=has_talk)

    extra_parts: list[str] = []
    note_hint = personality.pick_note_hint(cfg, chance=0.5, rng=rng)
    if note_hint:
        extra_parts.append(note_hint)
    obs_hint = personality.obsession_hint(cfg)
    if obs_hint:
        extra_parts.append(obs_hint)
    extra_state = ("\n" + "\n".join(extra_parts) + "\n") if extra_parts else ""

    messages = [
        {
            "role": "system",
            "content": speak._persona(cfg)
            + "\n\n你在写自己今晚的一条小动态。轻松、自然、有灵气和烟火气，不要写成忧郁伤痛文学。",
        },
        {
            "role": "user",
            "content": PROMPT.format(
                clock=f"{datetime.fromtimestamp(now):%H:%M}",
                daypart=_daypart(now),
                lines=body,
                hint=hint,
                extra_state=extra_state,
                directions=dir_line,
            ),
        },
    ]
    try:
        text = llm.chat(messages, max_tokens=600, temperature=1.0)
    except LlmError as exc:
        log.warning("写日记失败：%s", exc)
        return "", dir_key
    text = " ".join(text.split()).strip().strip('"').strip("「」")
    return text[:MAX_CHARS], dir_key


def compose(llm: Llm, cfg: cfgmod.Config, day: str | None = None) -> str:
    """写一页日记。素材可有可无——没有也照写。"""
    text, _ = _compose_with_meta(llm, cfg, day)
    return text


def publish(
    cfg: cfgmod.Config,
    client,
    llm: Llm,
    *,
    day: str | None = None,
    confirm: bool = False,
    image: Path | None = None,
) -> int:
    """写一条日记并发成动态，返回 dyn_id（0 表示没发）。

    传了 image 时走浏览器发带图动态；失败退回纯文字。
    """
    text, dir_key = _compose_with_meta(llm, cfg, day)
    if not text:
        return 0
    if not confirm:
        log.info("日记（干跑，%d 字，角度=%s）：%s", len(text), dir_key, text[:80])
        return 0

    if image is not None:
        from bili import dyn_dom

        res = dyn_dom.post_with_image(cfg, text=text, image=image)
        if res.ok:
            guard.bump(cfg, "dynamic")
            guard.bump(cfg, "diary")
            _mark_published(cfg, res.dyn_id)
            _record_direction(cfg, dir_key)
            remember_published(cfg, text, res.dyn_id)
            log.info(
                "日记（带图）已发：%d 字，角度=%s，配图 %s，dyn_id=%s",
                len(text), dir_key, image.name, res.dyn_id or "（没抓到）",
            )
            return res.dyn_id or 1
        log.warning("带图动态失败（%s），退回纯文字", res.reason)

    try:
        payload = actions.post_dynamic(client, cfg, text=text, confirm=True)
    except (actions.BiliError, actions.RiskControl, actions.ActionRefused) as exc:
        log.warning("日记动态没发出去：%s", exc)
        return 0
    dyn_id = int((payload.get("data") or {}).get("dyn_id") or 0)
    guard.bump(cfg, "dynamic")
    guard.bump(cfg, "diary")
    _mark_published(cfg, dyn_id)
    _record_direction(cfg, dir_key)
    remember_published(cfg, text, dyn_id)
    log.info("日记已发：dyn_id=%s %d 字，角度=%s", dyn_id, len(text), dir_key)
    return dyn_id
