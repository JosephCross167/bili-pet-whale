"""把一句私信解析成结构化指令。

刻意不做成"什么都能理解"：动作是白名单，解析不出来就 action=none，
让上层回到普通聊天。宁可少做一件事，也不要猜着做。
"""

from __future__ import annotations

from bili.llm import Llm, LlmError
from bili.logs import get

log = get("commands")

ACTIONS = (
    "like", "favorite", "coin", "triple",
    "share", "stats", "find", "relay", "pause", "resume", "mention", "none",
)

PROMPT = """\
把下面这句话解析成 JSON。只输出 JSON，不要解释。

{{"action": "...", "bvid": "", "keyword": "", "text": "", "target": "", "uids": []}}

action 只能是这几个：
- like / favorite：要给某个视频点赞/收藏。bvid 填 BV 号；句子里没给就留空（上层会追问）
- coin：要给某个视频投币。bvid 同上
- triple：一键三连（点赞+投币+收藏）。主人说「三连」「一键三连」「看完记得三连」都算；
  「这个好看，看完记得一键三连」→ action=triple，bvid 填 BV 号
- share：让发一条视频看看
- stats：问它今天做了什么、用了多少额度
- find：让找视频。keyword 填搜索词
- relay：让把一段话转给别人。text 是**要转达的原话，一字不改**；target 填 admin
- mention：在某个视频的评论区里 @ 一批人。uids 放要 @ 的 uid 数组（纯数字、去重、保持原顺序）；
  **只说了昵称或称呼（「@主人」「@管理员」「帮我在楼中楼@某人」）时，uids 留空但 action 仍然是 mention**；
  bvid 填那个视频的 BV 号；text 填随 @ 一起说的那句话（例如「我给他们推荐这个视频」），
  没说就留空，上层用默认文案
- pause：让它安静/别发/停一会儿
- resume：让它恢复/可以说话了
- none：其它一切（闲聊、撒娇、提问、**只是把视频分享给你看**）

规则：
- **「@你」只是称呼，不等于 mention**。句子里出现 @ 你的名字，只说明这句是冲你说的；
  只有在**要求你去 @ 别人**（「@这几位」「帮我在评论区@某人」，通常还带别人的 uid）时才是 mention。
- 「来看这个」「这是你吗」「这个好看」这类是**分享**，不是派活 → action=none，bvid 照填
- **否定不算请求**：「别点赞」「不用收藏了」→ action=none（不要执行反操作）
- text 里不要改写、不要加标点、不要总结，原样搬运
- uids 只收 5~12 位的纯数字；把视频号、年份、楼层号、集数之类的数字排除掉
- 没有把握就选 none

句子：「{sentence}」
"""


def _clean_uids(raw) -> list[int]:
    """只留 5~12 位纯数字，去重保序。模型偶尔会塞进字符串或浮点。"""
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for item in raw:
        text = str(item).strip()
        if text.endswith(".0"):
            text = text[:-2]
        if not text.isdigit():
            continue
        uid = int(text)
        if 5 <= len(text) <= 12 and uid not in out:
            out.append(uid)
    return out


def parse(llm: Llm, sentence: str) -> dict:
    messages = [
        {"role": "system", "content": "你只输出 JSON。"},
        {"role": "user", "content": PROMPT.format(sentence=sentence[:500])},
    ]
    try:
        data = llm.chat_json(messages, max_tokens=300, temperature=0)
    except LlmError as exc:
        log.warning("指令解析失败：%s", exc)
        return {"action": "none", "uids": []}
    action = str(data.get("action") or "none").strip()
    if action not in ACTIONS:
        action = "none"
    return {
        "action": action,
        "bvid": str(data.get("bvid") or "").strip(),
        "keyword": str(data.get("keyword") or "").strip()[:40],
        "text": str(data.get("text") or "").strip(),
        "target": str(data.get("target") or "").strip().lower(),
        "uids": _clean_uids(data.get("uids")),
    }
