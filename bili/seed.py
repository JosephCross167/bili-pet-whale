"""养推荐流：让宠物号"真的看"几条画像里最像口味的视频。

为什么不是按分区：分区是几百条视频混在一起，而 tag 就是「你喜欢的那件东西」。
所以这里直接拿画像的 Top tag 去搜视频，挑高播放的，真播一段。

两个来源轮着喂（单账号模式）：
- 管理员（admin）的口味画像 tag
- 宠物号自己的口味 tag（state/self_taste.json）
"""

from __future__ import annotations

import random
import time

from . import config as cfgmod
from . import taste
from .client import API, BiliError, Client
from .logs import get
from .store import atomic_write_json, read_json

log = get("seed")

TOP_TAGS = 8          # 每个来源取几个 tag 作为搜索词
GENERIC_TAGS = {
    "二次元", "可爱", "搞笑", "动画", "搞笑视频", "绘画", "剪辑",
    "日常", "生活", "吐槽", "游戏", "音乐", "手书",
}
VERIFY_TRIES = 3      # 每个 tag 最多验几条候选
PER_TAG_RESULTS = 12  # 每个 tag 取多少条候选
PER_DAY = 3
SECONDS = 25


def _seen_path(cfg: cfgmod.Config):
    return cfg.paths.state / "seed_seen.json"


def _load_seen(cfg: cfgmod.Config) -> dict:
    return read_json(_seen_path(cfg), {}) or {}


def top_tags(cfg: cfgmod.Config, uid: int, limit: int = TOP_TAGS) -> list[str]:
    """取画像里权重最高的 tag —— 但要跳过泛 tag，它们搜出来的东西全不相干。"""
    profile = taste.load(cfg, uid)
    tokens = profile.get("tokens") or {}
    picked: list[str] = []
    for tag, _ in sorted(tokens.items(), key=lambda kv: -kv[1]):
        if tag in GENERIC_TAGS:
            continue
        if len(tag.strip()) <= 1:
            continue
        picked.append(tag)
        if len(picked) >= limit:
            break
    return picked


def self_tags(cfg: cfgmod.Config, limit: int = TOP_TAGS) -> list[str]:
    """它自己的口味（`state/self_taste.json` 的 tokens），格式跟画像里的 tokens 一样。"""
    data = read_json(cfg.paths.state / "self_taste.json", {}) or {}
    tokens = data.get("tokens") or {}
    if not isinstance(tokens, dict):
        return []
    picked: list[str] = []
    for tag, _ in sorted(tokens.items(), key=lambda kv: -float(kv[1] or 0)):
        if not isinstance(tag, str) or tag.startswith("_") or tag == "version":
            continue
        if tag in GENERIC_TAGS or len(tag.strip()) <= 1:
            continue
        picked.append(tag)
        if len(picked) >= limit:
            break
    return picked


def verify(client: Client, bvid: str, tag: str) -> bool:
    """回头验一次：这条视频自己的 tag 里有没有目标 tag。"""
    actual = {t.strip().lower() for t in taste.tags_of(client, bvid)}
    if not actual:
        return False
    want = tag.strip().lower()
    return any(want == item or want in item for item in actual)


def search(client: Client, keyword: str, *, limit: int = PER_TAG_RESULTS) -> list[dict]:
    """按 tag 搜视频，按播放量排序。"""
    try:
        payload = client.get_wbi(
            f"{API}/x/web-interface/wbi/search/type",
            {
                "search_type": "video",
                "keyword": keyword,
                "order": "click",
                "page": 1,
                "page_size": 20,
            },
        )
    except (BiliError, Exception) as exc:  # noqa: BLE001
        log.warning("搜索「%s」失败：%s", keyword, type(exc).__name__)
        return []

    out: list[dict] = []
    for item in ((payload.get("data") or {}).get("result") or [])[:limit]:
        bvid = item.get("bvid")
        if not bvid:
            continue
        title = (item.get("title") or "").replace('<em class="keyword">', "").replace("</em>", "")
        out.append({"bvid": bvid, "title": title[:40], "tag": keyword})
    return out


def _take(client: Client, tags: list[str], seen: dict, used: set[str], want: int, source: str) -> list[dict]:
    """从一个来源的 tag 里挑 `want` 条（一个 tag 最多一条）。"""
    out: list[dict] = []
    pool = [t for t in tags if t]
    random.shuffle(pool)
    for tag in pool:
        if len(out) >= want:
            break
        tried = 0
        for item in search(client, tag):
            if item["bvid"] in seen or item["bvid"] in used:
                continue
            if tried >= VERIFY_TRIES:
                break
            tried += 1
            if verify(client, item["bvid"], tag):
                used.add(item["bvid"])
                out.append({**item, "source": source})
                break
    return out


def _tags_of(cfg: cfgmod.Config, source: str) -> list[str]:
    if source == "admin":
        return top_tags(cfg, cfg.targets.admin_uid)
    return self_tags(cfg)


def _rotate(cfg: cfgmod.Config) -> list[str]:
    """两个来源轮着来（admin / self），避免一直只喂同一边。"""
    order = ["admin", "self"]
    path = cfg.paths.state / "seed_cursor.json"
    data = read_json(path, {}) or {}
    i = int(data.get("i") or 0)
    rotated = order[i % 2 :] + order[: i % 2]
    atomic_write_json(path, {"i": (i + 1) % 2})
    return rotated


def pick(cfg: cfgmod.Config, client: Client, *, count: int = PER_DAY) -> list[dict]:
    """轮流从管理员画像和宠物自身口味里取 tag 搜视频。"""
    seen = _load_seen(cfg)
    used: set[str] = set()
    picked: list[dict] = []
    sources = _rotate(cfg)
    per_source = max(1, (count + len(sources) - 1) // len(sources))

    for src in sources:
        if len(picked) >= count:
            break
        tags = _tags_of(cfg, src)
        if not tags:
            continue
        need = min(per_source, count - len(picked))
        picked.extend(_take(client, tags, seen, used, need, src))

    if not picked:
        log.info("养推荐流：没有可用的候选（画像还没生成？）")
    return picked


def run(
    cfg: cfgmod.Config,
    client: Client,
    *,
    count: int = PER_DAY,
    seconds: int = SECONDS,
    seconds_max: int = 0,
) -> list[dict]:
    """真播几条，让推荐流记住。"""
    from bili import watch_video

    videos = pick(cfg, client, count=count)
    if not videos:
        return []

    seen = _load_seen(cfg)
    done: list[dict] = []
    for video in videos:
        dur = random.randint(seconds, max(seconds, seconds_max)) if seconds_max > seconds else seconds
        result = watch_video.watch(cfg, video["bvid"], seconds=dur)
        if result.ok:
            seen[video["bvid"]] = int(time.time())
            done.append({**video, "played": round(result.played_seconds, 1)})
            log.info(
                "养推荐流：看了 %s（source=%s, tag=%s）%.0f 秒",
                video["bvid"], video.get("source", "-"), video.get("tag"), result.played_seconds,
            )
        else:
            log.warning("养推荐流：%s 播放失败（%s）", video["bvid"], result.reason)
        time.sleep(random.randint(5, 12))

    if done:
        items = sorted(seen.items(), key=lambda kv: -kv[1])[:500]
        atomic_write_json(_seen_path(cfg), dict(items))
    return done
