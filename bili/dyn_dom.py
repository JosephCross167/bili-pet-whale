"""发带图动态：图片走浏览器上传，正文和发布走同一次表单提交。

为什么不用纯 API：
  - `POST /x/dynamic/feed/draw/upload_bfs` 这个图床接口，纯 requests 拼
    multipart 一直回 `4100001 参数错误`（字段名 binary/image/file 都试过、
    csrf 放 query 和 form 都试过、图片压到 262KB 也一样），但浏览器
    点「图片」按钮能传成功——中间还有前端自己算的东西，不打算再猜。
  - 纯文字动态走 `actions.post_dynamic`（JSON body + query 里 wbi 签名，
    已验证可靠），只有带图才走这里。
  - 图片超过约 2MB 或 webp 会「上传失败」，所以先转 JPEG 并压到长边 1600。

发布时的请求体（浏览器实测抓到的，留档）：
  POST /x/dynamic/feed/create/dyn?platform=web&csrf=...&w_rid=...&wts=...
  {"dyn_req": {"content": {"contents": [{"raw_text": "正文", "type": 1, "biz_id": ""}]},
               "pics": [{"img_src": "http://i0.hdslb.com/bfs/new_dyn/xxx.jpg",
                         "img_width": 1600, "img_height": 1200,
                         "img_size": 262.6, "ai_gen_pic": 0}],
               "scene": 2, "attach_card": null, "upload_id": "...",
               "meta": {"app_meta": {"from": "create.dynamic.web", "mobi_app": "web"}},
               "option": {"aigc": 2, "pic_mode": 0}}}
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from bili import config as cfgmod
from bili.logs import get

log = get("bilipet.dyn_dom")

MAX_SIDE = 1600
JPEG_QUALITY = 88
SHOT = "dyn_last.png"


@dataclass
class PostResult:
    ok: bool
    screenshot: str = ""
    reason: str = ""
    dyn_id: int = 0


def _cookies(cfg: cfgmod.Config) -> list[dict]:
    from .store import read_json

    saved = read_json(cfg.paths.state / "cookies.json", {}) or {}
    return [
        {"name": name, "value": str(value), "domain": ".bilibili.com", "path": "/"}
        for name, value in (saved.get("cookies") or {}).items()
    ]


def _prepare(cfg: cfgmod.Config, src: Path) -> Path:
    """转成 JPEG 并压到长边 1600 —— B 站图床吃不下 6MB 的 webp。"""
    from PIL import Image

    out = Path(cfg.paths.state) / "images" / (src.stem + ".jpg")
    out.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im = im.convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        im.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return out


def post_with_image(
    cfg: cfgmod.Config,
    *,
    text: str,
    image: Path,
    publish: bool = True,
) -> PostResult:
    """发一条带图动态。publish=False 只上传+填字，不点发布（调试用）。"""
    # 必须强制覆盖：Windows 上 TEMP 一直存在，setdefault 不会生效，
    # Playwright 就会去系统 Temp 里 mkdtemp，被沙箱拦成 EPERM。
    pw_tmp = Path(cfg.paths.state) / "pw-tmp"
    pw_tmp.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = os.environ["TMP"] = str(pw_tmp)

    from playwright.sync_api import sync_playwright

    jpg = _prepare(cfg, Path(image))
    log.info("动态配图已压缩：%s（%d KB）", jpg.name, jpg.stat().st_size // 1024)

    shot = Path(cfg.paths.state) / SHOT
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        try:
            ctx = browser.new_context(
                viewport={"width": 1440, "height": 1000},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
                ),
            )
            ctx.set_default_timeout(60_000)
            ctx.set_default_navigation_timeout(60_000)
            ctx.add_cookies(_cookies(cfg))
            page = ctx.new_page()
            # 抓 create/dyn 的响应，从里面拿 dyn_id——不然发完就找不着这条了
            captured: dict = {}

            def _on_response(resp) -> None:
                if "create/dyn" not in resp.url:
                    return
                try:
                    body = resp.json()
                except Exception:  # noqa: BLE001
                    return
                if body.get("code") != 0:
                    return
                data = body.get("data") or {}
                dyn_id = data.get("dyn_id") or data.get("dyn_id_str") or 0
                captured["dyn_id"] = int(dyn_id) if dyn_id else 0

            page.on("response", _on_response)
            page.goto("https://t.bilibili.com/", wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(6000)

            # 1) 选图上传
            with page.expect_file_chooser(timeout=20_000) as fc:
                page.locator(".bili-dyn-publishing__tools__item.pic").click()
            fc.value.set_files(str(jpg))
            log.info("已选图，等上传…")
            page.wait_for_timeout(30_000)

            # 2) 填正文
            page.locator(".bili-rich-textarea__inner").first.click()
            page.keyboard.type(text, delay=35)
            page.wait_for_timeout(1500)

            if not publish:
                page.screenshot(path=str(shot))
                return PostResult(True, screenshot=str(shot), reason="未发布（调试）")

            # 3) 发布 + 协议弹窗
            page.get_by_text("发布", exact=True).last.click(force=True)
            page.wait_for_timeout(4000)
            confirm = page.get_by_text("确认并发送", exact=True)
            if confirm.count():
                confirm.first.click(force=True)
                log.info("点了「确认并发送」")
            page.wait_for_timeout(15_000)

            page.screenshot(path=str(shot))
            return PostResult(
                True, screenshot=str(shot), dyn_id=int(captured.get("dyn_id") or 0)
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("发带图动态失败：%s", exc)
            try:
                page.screenshot(path=str(shot))
            except Exception:  # noqa: BLE001
                pass
            return PostResult(False, screenshot=str(shot), reason=f"{type(exc).__name__}: {exc}")
        finally:
            browser.close()
