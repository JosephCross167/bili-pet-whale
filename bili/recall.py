"""从旧记录里捞东西——"上次你说那个事后来怎么样了" 得靠它。

原来我们只有"存"没有"取"：`state/diary/*.jsonl` 写完没人读，
`state/my_comments.json` 存了几十条评论也没人回看，`bili/context.py`
只喂最近几轮。所以它永远想不起一个月前聊过什么。

这里不做向量库、不引新依赖，就用字符 2-gram 重合度打分——
中文短文本上够用，也足够快（一天最多几百条）。

两条纪律：
1. **不捞最近 24 小时内的**——那是当前对话，塞进去只会让它复读。
2. **只捞真的沾边的**：分数不过线就返回空，宁可没有上下文，
   也别硬塞一条无关的旧事让它"编"。
"""

from __future__ import annotations

import json
import re
import time

from bili import config as cfgmod
from bili.logs import get

log = get("recall")

MIN_SCORE = 0.18  # 2-gram 重合率下限
MIN_AGE = 24 * 3600  # 一天以内的算当前生活，不捞（捞了只会被复读）
MAX_AGE = 60 * 24 * 3600
_STOP = set("的了是我你他她它们这那在有就不也都和与着过要会能可以一个什么怎么这样那样")


def _grams(text: str, n: int = 2) -> set[str]:
    text = re.sub(r"\s+", "", text or "")
    if len(text) < n:
        return set()
    return {text[i : i + n] for i in range(len(text) - n + 1) if not set(text[i : i + n]) <= _STOP}


def _score(query: str, text: str) -> float:
    q = _grams(query)
    t = _grams(text)
    if not q or not t:
        return 0.0
    return len(q & t) / len(q)


def _diary_items(cfg: cfgmod.Config) -> list[dict]:
    out: list[dict] = []
    root = cfg.paths.state / "diary"
    if not root.exists():
        return out
    for path in sorted(root.glob("*.jsonl"), reverse=True)[:45]:  # 只看最近一个半月
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                text = str(item.get("text") or "").strip()
                ts = int(item.get("at") or 0)
                kind = str(item.get("kind") or "note")
                # 「刷到：…」这种流水账捞出来没意义，只留真的说过/写过的
                if kind == "watch" or text.startswith("刷到："):
                    continue
                if text and ts:
                    out.append({"ts": ts, "kind": "diary", "text": text})
        except OSError:
            continue
    return out


def _comment_items(cfg: cfgmod.Config) -> list[dict]:
    out: list[dict] = []
    path = cfg.paths.state / "my_comments.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return out
    rows = data if isinstance(data, list) else (data.get("items") or data.get("comments") or [])
    for row in rows:
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "").strip()
        ts = int(row.get("at") or row.get("ts") or 0)
        if text and ts:
            out.append({"ts": ts, "kind": "comment", "text": text, "title": row.get("video_title") or ""})
    return out


def recall(cfg: cfgmod.Config, query: str, *, limit: int = 2) -> list[dict]:
    """按 query 找几条旧记录。找不到就返回空列表，不硬凑。"""
    now = int(time.time())
    rows = _diary_items(cfg) + _comment_items(cfg)
    scored = []
    for row in rows:
        age = now - row["ts"]
        if age < MIN_AGE or age > MAX_AGE:
            continue
        s = _score(query, row["text"])
        if s >= MIN_SCORE:
            scored.append((s, row))
    scored.sort(key=lambda x: (-x[0], -x[1]["ts"]))
    return [row for _, row in scored[:limit]]


def as_context(items: list[dict]) -> str:
    """把捞出来的东西拼成给 prompt 看的一小段。没有就返回空串。"""
    if not items:
        return ""
    lines = []
    for it in items:
        when = time.strftime("%m-%d", time.localtime(it["ts"]))
        where = "日记" if it["kind"] == "diary" else "评论"
        lines.append(f"- {when}（{where}）{it['text'][:90]}")
    return "你以前说过/写过的几件事（可能跟现在有关，用得上就顺口提一句，用不上就别硬扯）：\n" + "\n".join(lines)
