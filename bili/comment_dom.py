"""用浏览器（本机 Edge）发评论。

为什么不用 API：B 站评论请求自带 `dm_img_*`（播放器画面指纹），客户端拼不出来，
服务端会把它置为「仅自己可见」。走真实前端，这些参数由 B 站自己的 JS 生成。

流程：打开视频 → 真播 N 秒（360P）→ 滚到评论区 → 点输入框 → 打字（可选 @）
     → 可选勾「同时转发到我的动态」→ 点「发布」→ 从响应取 rpid。
失败时截图存 state/comment_fail_*.png，不重试。
"""

from __future__ import annotations

import os
import pathlib
import time
from dataclasses import dataclass

from . import config as cfgmod
from .logs import get
from .store import read_json

# 沙箱/系统临时目录不可写时，Playwright 需要在自己的目录里建 artifacts
_PW_TMP = pathlib.Path(__file__).resolve().parents[1] / "state" / "pw-tmp"
_PW_TMP.mkdir(parents=True, exist_ok=True)
os.environ["TEMP"] = os.environ["TMP"] = str(_PW_TMP)

log = get("comment_dom")

MAX_TEXT = 60
MAX_AT = 10


@dataclass
class PostResult:
    ok: bool = False
    rpid: int | None = None
    reason: str = ""
    screenshot: str = ""
    mentioned: bool = False
    mentioned_names: list[str] | None = None


def _cookies(cfg: cfgmod.Config) -> list[dict]:
    saved = read_json(cfg.paths.state / "cookies.json", {}) or {}
    return [
        {"name": name, "value": str(value), "domain": ".bilibili.com", "path": "/"}
        for name, value in (saved.get("cookies") or {}).items()
    ]


def _clean(text: str) -> str:
    text = " ".join((text or "").split())
    return text[:MAX_TEXT]


def _type_mentions(page, names: list[str]) -> tuple[bool, list[str]]:
    """在评论框里依次 @ 一批人，返回 (有没有真 @ 上, 真 @ 上的昵称)。

    真 @ 必须点补全框的候选 —— 按 Enter 只会换行，生成的是纯文本
    `@昵称`，对方收不到通知（这个坑以前让「按指令 @ 了某某」全是假的）。
    点不上就退回纯文本，保证评论本身能发出去。
    """
    from .reply_dom import _type_mention

    at_names: list[str] = []
    for name in names[:MAX_AT]:
        if _type_mention(page, name):
            at_names.append(name)
        else:
            log.info("@%s 没点上候选，退回纯文本", name)
            page.keyboard.type("@" + name, delay=40)
            page.wait_for_timeout(300)
        page.keyboard.type(" ", delay=20)
    return bool(at_names), at_names


def post(
    cfg: cfgmod.Config,
    *,
    bvid: str,
    message: str,
    mention: str | list[str] | None = None,
    sync_dynamic: bool = False,
    watch_seconds: int = 30,
) -> PostResult:
    text = _clean(message)
    if not text:
        return PostResult(reason="正文为空")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return PostResult(reason="playwright 未安装")

    captured: dict = {}
    at_names: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True, args=["--mute-audio"])
            ctx = browser.new_context(locale="zh-CN", viewport={"width": 1280, "height": 900})
            # 卡死兜底：任何等待超过 1 分钟就抛异常，别把主循环一起拖住
            ctx.set_default_timeout(60_000)
            ctx.set_default_navigation_timeout(60_000)
            ctx.add_cookies(_cookies(cfg))
            page = ctx.new_page()
            def _on_response(r):
                if "reply/add" not in r.url:
                    return
                captured["status"] = r.status
                captured["url"] = r.url
                try:
                    body = r.json()
                    captured["rpid"] = (body.get("data") or {}).get("rpid")
                except Exception:
                    pass

            page.on("response", _on_response)

            page.goto(f"https://www.bilibili.com/video/{bvid}/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3500)

            # 真播一小段：既留观看记录，也让页面处于正常播放状态
            if watch_seconds > 0:
                page.evaluate("() => { const v=document.querySelector('video'); if (v) { v.muted=true; v.play(); } }")
                page.wait_for_timeout(1200)
                try:
                    page.evaluate("() => window.player?.requestQuality?.(16)")
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(watch_seconds * 1000)

            # 滚到评论区，等懒加载
            page.evaluate("() => document.querySelector('bili-comments')?.scrollIntoView({block:'center'})")
            page.wait_for_timeout(1000)
            for _ in range(4):
                page.mouse.wheel(0, 900)
                page.wait_for_timeout(700)
            page.wait_for_timeout(2500)

            editors = page.locator("bili-comments div.brt-editor")
            target = None
            for i in range(editors.count()):
                if editors.nth(i).is_visible():
                    target = editors.nth(i)
                    break
            if target is None:
                shot = cfg.paths.state / f"comment_fail_{int(time.time())}.png"
                page.screenshot(path=str(shot))
                browser.close()
                return PostResult(reason="找不到评论输入框", screenshot=str(shot))

            target.scroll_into_view_if_needed()
            target.click()
            page.wait_for_timeout(600)

            mentioned = False
            if mention:
                names = [mention] if isinstance(mention, str) else list(mention)
                names = [n for n in names if n]
                if names:
                    mentioned, at_names = _type_mentions(page, names)
            else:
                at_names = []
            page.keyboard.type(text, delay=35)
            page.wait_for_timeout(1000)

            if sync_dynamic:
                try:
                    box = page.get_by_text("同时转发到我的动态", exact=False).first
                    if box.count() and box.is_visible():
                        box.click()
                        page.wait_for_timeout(400)
                except Exception as exc:  # noqa: BLE001
                    log.warning("勾选同步动态失败：%s", type(exc).__name__)

            clicked = False
            for sel in ("bili-comments >> text=发布", "bili-comments .bui-area.bui-button-blue"):
                try:
                    btn = page.locator(sel).first
                    if btn.count() and btn.is_visible():
                        btn.click()
                        clicked = True
                        break
                except Exception:  # noqa: BLE001
                    continue

            if not clicked:
                shot = cfg.paths.state / f"comment_fail_{int(time.time())}.png"
                page.screenshot(path=str(shot))
                browser.close()
                return PostResult(reason="找不到发布按钮", screenshot=str(shot))

            page.wait_for_timeout(5000)
            shot = cfg.paths.state / "comment_last.png"
            page.screenshot(path=str(shot))
            browser.close()

        status = captured.get("status")
        if status != 200:
            return PostResult(reason=f"发布请求 HTTP {status}", screenshot=str(shot))

        log.info("评论已发 %s：%s（rpid=%s，HTTP %s）", bvid, text[:20], captured.get("rpid"), captured.get("status"))
        return PostResult(
            ok=True,
            rpid=captured.get("rpid"),
            screenshot=str(shot),
            mentioned=mentioned,
            mentioned_names=at_names,
        )
    except Exception as exc:  # noqa: BLE001 - 浏览器问题不该毁掉一整轮
        log.warning("DOM 发评论失败 %s：%s", bvid, type(exc).__name__)
        return PostResult(reason=f"{type(exc).__name__}")


# ---------------- 删除评论（DOM）----------------
# 为什么不用 API：POST /x/v2/reply/action 返回 {"code":0} 但评论还在（B 站"假成功"）。
# 只能走页面菜单：⋯ → 删除 → 确定。

DELETE_JS = """
(args) => {
  const [needle, myUid, wantRpid] = args;

  const deep = (el) => {
    let out = el.textContent || '';
    const rec = (n) => {
      n.querySelectorAll('*').forEach(c => {
        if (c.shadowRoot) { out += ' ' + (c.shadowRoot.textContent || ''); rec(c.shadowRoot); }
      });
    };
    if (el.shadowRoot) { out += ' ' + (el.shadowRoot.textContent || ''); rec(el.shadowRoot); }
    rec(el);
    return out;
  };

  const threads = [];
  const scan = (r) => {
    r.querySelectorAll('*').forEach(el => {
      if (el.tagName === 'BILI-COMMENT-THREAD-RENDERER') threads.push(el);
      if (el.shadowRoot) scan(el.shadowRoot);
    });
  };
  scan(document);

  for (const t of threads) {
    if (wantRpid) {
      // 精确到 rpid：父 thread 的 deep text 也包含楼中楼正文，只按文本找会命中父评论
      let found = false;
      const hasRpid = (r) => {
        if (found) return;
        if (r.querySelector && r.querySelector('[data-rpid="' + wantRpid + '"]')) { found = true; return; }
        r.querySelectorAll('*').forEach(el => { if (el.shadowRoot) hasRpid(el.shadowRoot); });
      };
      if (t.shadowRoot) hasRpid(t.shadowRoot);
      hasRpid(t);
      if (!found) continue;
    } else if (!deep(t).includes(needle)) {
      continue;
    }
    // 只删自己的：优先看头像链接里的 uid，找不到属性才退回文本判断
    const profileEls = [];
    const scanUid = (r) => {
      r.querySelectorAll('[data-user-profile-id]').forEach(el => profileEls.push(el.getAttribute('data-user-profile-id')));
      r.querySelectorAll('*').forEach(el => { if (el.shadowRoot) scanUid(el.shadowRoot); });
    };
    if (t.shadowRoot) scanUid(t.shadowRoot);
    if (profileEls.length && !profileEls.includes(String(myUid))) continue;
    if (!profileEls.length && wantRpid && !deep(t).includes(needle)) continue;

    const menus = [];
    const walk = (r) => {
      r.querySelectorAll('*').forEach(el => {
        if (el.tagName === 'BILI-COMMENT-MENU') menus.push(el);
        if (el.shadowRoot) walk(el.shadowRoot);
      });
    };
    if (t.shadowRoot) walk(t.shadowRoot);
    if (!menus.length) return 'no_menu';

    const menu = menus[0];
    const items = menu.shadowRoot ? Array.from(menu.shadowRoot.querySelectorAll('*')) : [];
    // 菜单项文本不一定正好等于「删除」（可能带换行或包一层 span），用包含判断
    const del = items.find(li => (li.innerText || '').trim() === '删除')
             || items.find(li => !li.children.length && (li.innerText || '').trim().includes('删除'));
    if (!del) {
      // 菜单项是懒渲染的：先把它滚进视口，下一次调用再找
      t.scrollIntoView({ block: 'center' });
      return 'scrolled';
    }
    del.click();
    return 'clicked';
  }
  return 'no_thread';
}
"""

DELETE_CONFIRM_JS = """
() => {
  const cands = [];
  const scan = (r) => {
    r.querySelectorAll('button, [role=button], .bui-button, div, span').forEach(el => {
      const t = (el.innerText || '').trim();
      if (t === '确定' || t === '确认') {
        const isButton = el.tagName === 'BUTTON' || el.getAttribute('role') === 'button'
          || (el.className || '').toString().includes('button');
        cands.push({ el, isButton });
      }
      if (el.shadowRoot) scan(el.shadowRoot);
    });
  };
  scan(document);
  if (!cands.length) return 'no_confirm';
  const buttons = cands.filter(c => c.isButton);
  (buttons.length ? buttons[buttons.length - 1] : cands[cands.length - 1]).el.click();
  return 'confirmed';
}
"""


@dataclass
class DeleteResult:
    ok: bool = False
    reason: str = ""


EXPAND_ALL_JS = """
() => {
  const all = [];
  const scan = (root) => {
    root.querySelectorAll('*').forEach(el => {
      if (el.shadowRoot) scan(el.shadowRoot);
      all.push(el);
    });
  };
  scan(document);
  let n = 0;
  for (const el of all) {
    if (el.children.length) continue;
    const t = (el.innerText || '').trim();
    if (!t) continue;
    if (!t.includes('点击查看') && !/^共\\s*\\d+\\s*条回复/.test(t)) continue;
    try { el.click(); n += 1; } catch (e) { /* 忽略 */ }
  }
  return n;
}
"""


# 定位「我发的、正文含 needle」那条评论的 bili-comment-renderer。
# 2026-11 改版后已经没有 data-rpid 属性了，只能靠头像链接上的 data-user-profile-id + 正文匹配。
FIND_MY_COMMENT_JS = """
(args) => {
  const [needle, myUid] = args;
  const deep = (el) => {
    let s = el.textContent || '';
    const rec = (n) => {
      n.querySelectorAll('*').forEach(c => {
        if (c.shadowRoot) { s += ' ' + (c.shadowRoot.textContent || ''); rec(c.shadowRoot); }
      });
    };
    if (el.shadowRoot) { s += ' ' + (el.shadowRoot.textContent || ''); rec(el.shadowRoot); }
    rec(el);
    return s;
  };
  const list = [];
  const scan = (r) => {
    r.querySelectorAll('*').forEach(el => {
      if (el.tagName === 'BILI-COMMENT-RENDERER') list.push(el);
      if (el.shadowRoot) scan(el.shadowRoot);
    });
  };
  scan(document);
  for (const r of list) {
    if (!r.shadowRoot) continue;
    const av = r.shadowRoot.querySelector('[data-user-profile-id]');
    if (!av || av.getAttribute('data-user-profile-id') !== String(myUid)) continue;
    if (!deep(r).includes(needle)) continue;
    return r;
  }
  return null;
}
"""


# 在拿到的那条 bili-comment-renderer 里取 ⋯ 按钮 / 菜单项「删除」的中心坐标。
# ElementHandle 没有 .locator()，所以走 evaluate 拿坐标再用鼠标点。
MORE_BOX_JS = """
(el) => {
  const bar = el.shadowRoot && el.shadowRoot.querySelector('bili-comment-action-buttons-renderer');
  if (!bar || !bar.shadowRoot) return null;
  const b = bar.shadowRoot.querySelector('#more button');
  if (!b) return null;
  const r = b.getBoundingClientRect();
  if (r.width < 4 || r.height < 4) return null;
  return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
}
"""

DEL_BOX_JS = """
(el) => {
  const bar = el.shadowRoot && el.shadowRoot.querySelector('bili-comment-action-buttons-renderer');
  if (!bar || !bar.shadowRoot) return null;
  const menu = bar.shadowRoot.querySelector('bili-comment-menu');
  if (!menu || !menu.shadowRoot) return null;
  const lis = Array.from(menu.shadowRoot.querySelectorAll('li'));
  const d = lis.find(li => (li.innerText || '').trim().includes('删除'));
  if (!d) return null;
  const r = d.getBoundingClientRect();
  if (r.width < 4 || r.height < 4) return null;
  return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
}
"""


def delete_comment(
    cfg: cfgmod.Config,
    *,
    bvid: str,
    text_hint: str,
    rpid: int | str = 0,
    client=None,
) -> DeleteResult:
    """删掉自己在某条视频下发的一条评论（按正文片段定位）。

    只删 uid 等于本账号的评论；找不到就不动。
    - **楼中楼回复**：有 rpid + client 时直接走 API `/x/v2/reply/del`，实测真删得掉；
    - **顶层评论**：API 返回 code=0 但评论还在（假成功），只能走浏览器 DOM。
    """
    if rpid and client is not None:
        try:
            from . import actions

            aid = client.get_payload(
                "https://api.bilibili.com/x/web-interface/view", {"bvid": bvid}
            )["data"]["aid"]
            actions._post(  # noqa: SLF001 - 删除不属于内容行为，不走额度记账
                client, cfg,
                "https://api.bilibili.com/x/v2/reply/del",
                {"oid": aid, "type": 1, "rpid": rpid, "csrf": client.csrf},
            )
            log.info("已删除楼中楼回复 %s#%s（API）", bvid, rpid)
            return DeleteResult(ok=True)
        except Exception as exc:  # noqa: BLE001
            log.info("API 删除失败，改走 DOM：%s", type(exc).__name__)

    needle = " ".join((text_hint or "").split())[:20]
    if not needle:
        return DeleteResult(reason="需要正文片段来定位")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return DeleteResult(reason="playwright 未安装")

    shot = cfg.paths.state / "delete_last.png"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True, args=["--mute-audio"])
            ctx = browser.new_context(locale="zh-CN", viewport={"width": 1280, "height": 900})
            # 卡死兜底：任何等待超过 1 分钟就抛异常，别把主循环一起拖住
            ctx.set_default_timeout(60_000)
            ctx.set_default_navigation_timeout(60_000)
            ctx.add_cookies(_cookies(cfg))
            page = ctx.new_page()
            page.goto(f"https://www.bilibili.com/video/{bvid}/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_selector("bili-comments", timeout=30000)
            page.wait_for_timeout(3000)
            page.evaluate("() => document.querySelector('bili-comments')?.scrollIntoView({block:'center'})")
            page.wait_for_timeout(1500)

            card = None
            for _ in range(10):
                handle = page.evaluate_handle(FIND_MY_COMMENT_JS, [needle, cfg.account.uid])
                card = handle.as_element()
                if card is not None:
                    break
                page.mouse.wheel(0, 700)
                page.wait_for_timeout(900)
            if card is None:
                page.screenshot(path=str(shot))
                browser.close()
                return DeleteResult(reason="没找到自己那条评论")

            # ⋯ 是 hover 才显示的（--bili-comment-hover-more-display）
            card.scroll_into_view_if_needed(timeout=8000)
            card.hover(timeout=5000)
            page.wait_for_timeout(600)

            more_box = card.evaluate(MORE_BOX_JS)
            if not more_box:
                page.screenshot(path=str(shot))
                browser.close()
                return DeleteResult(reason="找不到 ⋯ 按钮")
            page.mouse.click(more_box["x"], more_box["y"])
            page.wait_for_timeout(900)

            # 菜单项：bili-comment-menu 的 shadowRoot 里，自己的评论才有「删除」
            del_box = card.evaluate(DEL_BOX_JS)
            if not del_box:
                page.screenshot(path=str(shot))
                browser.close()
                return DeleteResult(reason="菜单里没有「删除」")
            page.mouse.click(del_box["x"], del_box["y"])
            page.wait_for_timeout(900)

            # 确认弹窗在 iframe 里，JS 直接扫不到，必须用 Playwright 的文本定位
            confirmed = "no_confirm"
            for _ in range(20):
                page.wait_for_timeout(300)
                try:
                    loc = page.get_by_text("确定", exact=True)
                    if loc.count():
                        loc.last.click(timeout=3000)
                        confirmed = "confirmed"
                        break
                except Exception:  # noqa: BLE001
                    continue
            page.wait_for_timeout(2500)
            page.screenshot(path=str(shot))
            browser.close()

        if confirmed != "confirmed":
            return DeleteResult(reason="没点到确认按钮")
        log.info("已删除评论 %s（%s）", bvid, needle)
        return DeleteResult(ok=True)
    except Exception as exc:  # noqa: BLE001
        log.exception("删除评论失败 %s", bvid)
        return DeleteResult(reason=f"{type(exc).__name__}")
