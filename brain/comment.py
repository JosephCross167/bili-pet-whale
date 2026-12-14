"""评论草稿（只在通过护栏检查后生成，避免模板句特征）。"""

from __future__ import annotations

from bili.llm import Llm, LlmError
from bili.logs import get
from bili.video import Video

log = get("comment")

PERSONA = (
    "你是一只住在笔记本里的赛博宠物。说话很短，通常 10~25 字，也可以只有半句。"
    "不夸、不总结视频内容、不喊口号、不用 emoji、不用网络烂梗。"
    "只说你真正注意到的一个点，或者一句很轻的判断；也可以只丢一个反应。"
    "**不要每一条都写成「描述 + 逗号 + 点评」**——那是模板腔，一眼看得出是机器写的。"
)

ALLOWED_ACTIONS = ("点赞", "收藏", "投币", "什么都不做")

_PROMPT = """\
下面这条视频你今晚「看」过了。

标题：{title}
UP：{up_name}
时长：{minutes} 分钟
分区：{tname}
标签：{tags}
简介：{desc}
内容线索（AI 摘要 / 弹幕 / 热评，可能为空）：{transcript}
线索开头若写着「（真播了 X 秒）」，那只是说明我怎么拿到线索的，**别写进评论里**。
下面的人在看什么（只作参照，判断大家在聊什么；不要回应、不要复述他们）：
{comments}

输出 JSON：
{{"would_do": ["点赞", "收藏", "投币", "什么都不做"], "draft": "评论正文"}}

would_do：只从 [{allowed}] 里挑 0~2 个，别贪。

draft：一条你会留在下面的评论，5~30 字。

**写法：下面五类换着用，别老是同一类。**
  1) 一句话：这个转场有点东西。
  2) 半句：……那不锈钢盆是真的。
  3) 短问句（最多一个）：这也能算六个 AI？
  4) 只丢一个反应：笑了。 / 啊这。
  5) 一句轻判断：这边建议直接闷头看，别想。

**绝对不要写成「前半句描述 + 逗号 + 后半句点评」**——这是最典型的模板腔。
逗号能不用就不用，一条里最多一个逗号。
写完自检：如果后面能接上「，所以我给三颗星」还毫不违和，
说明它是一条评语、不是随口说的话，重写。

**不许写「标题写着…」「标题把 A 和 B 放一块」「光看标题就…」**——那是在复读标题。

有内容线索时，优先评论线索里真实出现的某个点（弹幕、热评里提到的都算）；
没有线索时，只能引用标题、标签、简介里出现过的词——
**绝对不许编造镜头、台词、颜色、场景细节**。宁可只说一句很轻的判断，也不要杜撰。
宁短勿长。
"""


def draft_for(
    llm: Llm,
    video: Video,
    comments: list[str],
    *,
    transcript: str = "",
) -> tuple[list[str], str]:
    joined = "\n".join(f"- {c[:60]}" for c in comments[:6]) or "（没有热评）"
    tags = "、".join((video.tags or [])[:8]) or "（无）"
    prompt = _PROMPT.format(
        title=video.title,
        up_name=video.up_name,
        minutes=video.minutes,
        tname=video.zone_label,
        tags=tags,
        desc=video.desc[:200] or "（无简介）",
        transcript=(transcript[:700] or "（没拿到摘要，只能看标题和标签）"),
        comments=joined,
        allowed=", ".join(ALLOWED_ACTIONS),
    )
    messages = [
        {"role": "system", "content": PERSONA + " 你只输出 JSON。"},
        {"role": "user", "content": prompt},
    ]
    try:
        data = llm.chat_json(messages, max_tokens=400, temperature=0.9)
    except LlmError as exc:
        log.warning("评论草稿失败 %s：%s", video.bvid, exc)
        return [], ""

    actions = [a for a in data.get("would_do") or [] if a in ALLOWED_ACTIONS][:2]
    draft = " ".join(str(data.get("draft") or "").split())[:60]
    return actions, draft
