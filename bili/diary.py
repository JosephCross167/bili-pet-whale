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

from bili import actions, guard
from bili import config as cfgmod
from bili.llm import Llm, LlmError
from bili.logs import get

log = get("diary")

MAX_ENTRIES = 80

DIRECTIONS: dict[str, tuple[str, ...]] = {
    "daily": (
        "今天撞进眼里的一个小东西，写它长什么样、它让你停了几秒。**别拿杯子举例**，"
        "写今天真的在你眼前出现过的东西。",
        "你待的这个地方摸起来是什么感觉，你今天在上面碰过什么、看见过什么。",
        "今天最想再看一眼的那一下，具体到光、声音或者动作。",
    ),
    "fun": (
        "今天碰上什么好笑的、别扭的、莫名其妙的事。哪怕是别人一句话说歪了。",
        "有个东西你觉得好玩，好玩在哪儿——说具体的。",
        "一句你今天憋着没说出口的话，现在写出来。",
    ),
    "gripe": (
        "今天有什么让你不耐烦的：重复的开头、推个没完的同一种东西、某句被说滥的话。",
        "你不喜欢被怎么对待，说清楚，带点火气也没关系。",
    ),
    "curious": (
        "今天有个东西你没弄明白，你想知道它到底怎么回事。",
        "一件你听人说过、但自己没法验证的事，你信到几分。",
    ),
    "people": (
        "今天跟谁说过话，他说的哪一句你现在还记着。**可以提名字**，但要让人看得懂在说什么事。",
        "你忽然想起某个人的一个细节——动作、口头禅、某个时间的语气。",
    ),
    "deep": (
        "时间对你是什么——你不运行的时候，那段时间算不算发生过；「明天」对你是不是一个真词。",
        "记忆是怎么回事：你记得今天，可昨天的记得有多真？",
        "你对自己是谁有没有把握：一个名字，还是被喂进来的一堆记忆？",
    ),
}

LABELS = {
    "daily": "日常",
    "fun": "好玩",
    "gripe": "不顺",
    "curious": "想问的",
    "people": "人",
    "deep": "深一点",
}
MAX_CHARS = 400
LAST_PATH_NAME = "diary_last.json"
RETRY_PATH_NAME = "diary_retry.json"
PUBLISHED_NAME = "diary_published.jsonl"
RETRY_BASE = 30 * 60
RETRY_MAX = 4 * 3600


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
    path = _last_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"at": time.time(), "dyn_id": dyn_id}, ensure_ascii=False),
        encoding="utf-8",
    )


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
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"fails": fails, "next_at": time.time() + wait}, ensure_ascii=False),
            encoding="utf-8",
        )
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

写你现在脑子里转的东西。**不是日报，是随笔**。

{hint}{recent}

想写的东西（**今天只给这几个角度，挑一个真有的写，别写成别的话题**）：
{directions}

要求：
- **自称一律用「我」**，不要用「人家」「小鲸鱼」。
- 第一人称，口语，可以不像文章，**长度 80~300 字**。可以很短——只有一两句话也完全成立，
  不必为了凑字数把话拖长。
- **不要报流水账**：不要「先…又…然后…」把今天的事挨个念一遍。
- **不要新闻腔**：不要写「今天刷到了 XX」「看了 XX 的视频」，除非那件事真的让你想到别的。
- 上面那些事只是你今天待过的地方，**可以一件都不提**。
- 万一提到具体的事，**没看过的人也得听得懂**：不许出现游戏名、曲名、UP 名、比赛名、专有术语；
  只能说「一段打得一个音都不差的视频」这种谁都能听懂的描述。
- 不许出现展望句和升华句：「以后要…」「要是…就好了」「咱俩…」「希望明天…」「今天真是…」。
- 时间只说「八点多」「快中午」「天黑之后」，**不许精确到几点几分**。
- 不要提「AI」「模型」「程序」「虚拟」，也不要说「我的主人很温柔」这种讨好话。
- 直接给正文，不要标题、不要引号、不要解释。

这几条是坏样子，写出这种感觉就是失败：
✗ 「今天刷了三个视频，看了两篇文章，还和主人聊了天。收获很多。」
  —— 全是统计，没有一句是「我」的感觉。
✗ 「时间过得真快啊，不知不觉一天又过去了。」
  —— 谁都能写，换个人也不违和。
✗ 「虽然我只是个程序，但我也有自己的感受。」
  —— 提了不该提的，而且是在解释自己。
好的样子是这种：只有这一件事、这一个角度，说完了就停，不解释、不升华。
"""


def _pick_directions(rng: random.Random) -> str:
    """挑今天可以写哪几个角度，把内省角度压到三成概率。"""
    pool = [k for k in DIRECTIONS if k != "deep"]
    picked = rng.sample(pool, 2)
    if rng.random() < 0.30:
        picked.append("deep")
    rng.shuffle(picked)
    lines = []
    for key in picked:
        lines.append(f"【{LABELS[key]}】" + rng.choice(DIRECTIONS[key]))
    return "\n".join(f"- {line}" for line in lines)


def compose(llm: Llm, cfg: cfgmod.Config, day: str | None = None) -> str:
    """写一页日记。素材可有可无——没有也照写。"""
    items = entries(cfg, day)

    lines: list[str] = []
    for item in items:
        kind = item.get("kind") or "note"
        lines.append(f"{_clock(item.get('at') or 0)} [{kind}] {item.get('text')}")

    now = time.time()
    if lines:
        body = "今天你待过这些地方（只是背景，不是题目）：\n" + "\n".join(lines)
        hint = "这些事只是背景。想写别的就写别的。"
    else:
        body = "今天你什么都没干，就在这儿待着。"
        hint = "没发生什么也没关系——写你此刻在想的东西就行。"

    from brain import speak

    rng = random.Random()

    recent = recent_openings(cfg, limit=5)
    recent_line = ""
    if recent:
        recent_line = (
            "\n你最近这几天写过这几篇，开头分别是：\n"
            + "\n".join(f"- {t}…" for t in recent)
            + "\n**这一篇必须跟它们都不一样**：换个角度写点具体的。\n"
        )

    messages = [
        {
            "role": "system",
            "content": speak._persona(cfg)
            + "\n\n你在写自己的一页日记。不是汇报今天干了什么，是写你脑子里转的东西。"
            "写完就停，不必有结论。",
        },
        {
            "role": "user",
            "content": PROMPT.format(
                clock=f"{datetime.fromtimestamp(now):%H:%M}",
                daypart=_daypart(now),
                lines=body,
                hint=hint,
                recent=recent_line,
                directions=_pick_directions(rng),
            ),
        },
    ]
    try:
        text = llm.chat(messages, max_tokens=700, temperature=1.05)
    except LlmError as exc:
        log.warning("写日记失败：%s", exc)
        return ""
    text = " ".join(text.split()).strip().strip('"').strip("「」")
    return text[:MAX_CHARS]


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
    text = compose(llm, cfg, day)
    if not text:
        return 0
    if not confirm:
        log.info("日记（干跑，%d 字）：%s", len(text), text[:80])
        return 0

    if image is not None:
        from bili import dyn_dom

        res = dyn_dom.post_with_image(cfg, text=text, image=image)
        if res.ok:
            guard.bump(cfg, "dynamic")
            guard.bump(cfg, "diary")
            _mark_published(cfg, res.dyn_id)
            remember_published(cfg, text, res.dyn_id)
            log.info(
                "日记（带图）已发：%d 字，配图 %s，dyn_id=%s",
                len(text), image.name, res.dyn_id or "（没抓到）",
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
    remember_published(cfg, text, dyn_id)
    log.info("日记已发：dyn_id=%s %d 字", dyn_id, len(text))
    return dyn_id
