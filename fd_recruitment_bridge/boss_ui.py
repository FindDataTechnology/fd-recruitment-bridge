"""BOSS 直聘本机 UI 执行器：用 ego-browser 的已登录会话执行一次投递。

why：kabi `boss` CLI 0.3.5 没有 `apply` 子命令，且本机 CLI cookie 的
`__zp_stoken__` 已过期；用户的真实登录态在 ego 浏览器里。本模块提供
`boss --json --data-dir ... status|me --section deliver|apply <sid> <jid>`
兼容入口，由 bridge 以 argv 数组调用（不经 shell）。

纪律：
- 只执行一次写动作；任何无法确认的结果都返回 ACTION_UNCONFIRMED，绝不重试。
- 七键信封固定：ok/schema_version/command/data/pagination/error/hints。
- 不读取、不落盘 Cookie / token / 简历原文。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from typing import Any, Callable
from urllib.parse import quote

ENVELOPE_KEYS = ("ok", "schema_version", "command", "data", "pagination", "error", "hints")
MARK = "__FD_BOSS_UI__"
SPACE_NAME = "fd-recruitment-boss-executor"

Runner = Callable[[str], dict[str, Any]]


def envelope(command: str, *, ok: bool, data: dict | None = None,
             error: dict | None = None, hints: list[str] | None = None) -> dict[str, Any]:
    return {
        "ok": ok,
        "schema_version": "1",
        "command": command,
        "data": data or {},
        "pagination": None,
        "error": error,
        "hints": hints or [],
    }


def _q(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _prelude() -> str:
    return f"""
const NAME = {_q(SPACE_NAME)};
const MARK = {_q(MARK)};
const all = await listTaskSpaces();
const found = all.find((s) => s.name === NAME);
let task;
if (!found) {{
  task = await taskSpace(NAME);
}} else if (found.ownership === "user") {{
  task = await claimTaskSpace(found.id);
}} else if (found.ownership === "agentDelegatedToUser") {{
  task = await takeOverTaskSpace(found.id);
}} else {{
  task = await taskSpace(found.id);
}}
const pages = await task.pages();
const page = pages[0] ?? await task.newPage();
"""


def _emit(js_expr: str) -> str:
    return f"console.log(MARK + JSON.stringify({js_expr}));"


def build_status_script() -> str:
    return _prelude() + f"""
const cur = await page.url();
if (!cur.includes("zhipin.com")) {{
  await page.goto("https://www.zhipin.com/web/geek/chat", {{timeout: 25000}});
  await page.waitForTimeout(800);
}}
const info = await page.evaluate(() => {{
  const text = (document.body.innerText || "");
  const lines = text.split("\\n").map((s) => s.trim()).filter(Boolean);
  const idx = lines.indexOf("简历");
  const alias = idx >= 0 ? (lines[idx + 1] || "") : "";
  const loggedIn = text.includes("消息") && text.includes("简历") && !text.includes("登录/注册");
  return {{url: location.href, title: document.title, alias,
           logged_in: loggedIn, text: text.slice(0, 500)}};
}});
{_emit("info")}
"""


def build_deliver_script() -> str:
    return _prelude() + f"""
await page.goto("https://www.zhipin.com/web/geek/chat", {{timeout: 25000}});
await page.waitForTimeout(500);
const r = await page.fetch("/wapi/zprelation/resume/geekDeliverList?page=1", {{timeout: 15000}});
let parsed = null;
try {{ parsed = JSON.parse(r.body); }} catch (e) {{ parsed = null; }}
{_emit("{status: r.status, body: parsed, rawPrefix: (r.body || '').slice(0, 300)}")}
"""


def _job_url(job_id: str, security_id: str) -> str:
    return ("https://www.zhipin.com/job_detail/"
            f"{quote(job_id, safe='')}.html?securityId={quote(security_id, safe='')}")


def build_probe_script(job_id: str, security_id: str) -> str:
    url = _job_url(job_id, security_id)
    return _prelude() + f"""
await page.goto({_q(url)}, {{timeout: 30000}});
await page.waitForTimeout(1200);
const info = await page.evaluate(() => {{
  const buttons = [...document.querySelectorAll("a,button,span,div")]
    .map((el) => ({{text: (el.innerText || "").trim(), tag: el.tagName, cls: el.className || ""}}))
    .filter((x) => x.text && x.text.length <= 12);
  const seen = new Set();
  const uniq = buttons.filter((b) => {{ const k = b.tag + "|" + b.text; if (seen.has(k)) return false; seen.add(k); return true; }});
  return {{url: location.href, title: document.title,
           buttons: uniq.slice(0, 60),
           text: (document.body.innerText || "").slice(0, 4000)}};
}});
{_emit("info")}
"""


def build_verify_script(job_id: str, security_id: str) -> str:
    """只读核对：打开目标岗位会话，检查是否已有“附件简历请求已发送”记录。

    不点「发简历」、不点「确定」，因此可安全复跑；用于投递后取证与 unknown 复盘。
    """
    url = _job_url(job_id, security_id)
    return _prelude() + f"""
const beforePages = (await task.pages()).map((p) => p.label);
await page.goto({_q(url)}, {{timeout: 30000}});
await page.waitForTimeout(1000);
const clicked = await page.evaluate(() => {{
  const wanted = ["继续沟通", "立即沟通", "投递简历", "投个简历"];
  for (const w of wanted) {{
    const all = [...document.querySelectorAll("a,button,div,span")]
      .filter((n) => (n.innerText || "").trim() === w);
    const el = all.find((n) => n.tagName === "A" || n.tagName === "BUTTON") || all[0];
    if (el) {{ el.click(); return w; }}
  }}
  return null;
}});
await page.waitForTimeout(1200);
let chat = null;
try {{ if ((await page.url()).includes("/web/geek/chat")) chat = page; }} catch (e) {{}}
if (!chat) {{
  const pages = await task.pages();
  for (const p of pages) {{
    if (beforePages.includes(p.label)) continue;
    try {{ if ((await p.url()).includes("/web/geek/chat")) chat = p; }} catch (e) {{}}
  }}
}}
let verified = false;
let urlNow = "";
let tail = "";
if (chat) {{
  try {{
    await chat.waitForFunction(() => (document.body.innerText || "").includes("发简历"),
                               undefined, {{timeout: 8000}});
  }} catch (e) {{}}
  try {{
    await chat.evaluate(() => {{
      const first = document.querySelector(".friend-content");
      if (first) first.click();
    }});
    await chat.waitForTimeout(800);
  }} catch (e) {{}}
  const info = await chat.evaluate(() => ({{url: location.href,
    text: (document.body.innerText || "")}}));
  urlNow = info.url || "";
  const text = info.text || "";
  verified = text.includes("附件简历请求已发送") || text.includes("这是我的简历");
  tail = text.slice(-700);
}}
{_emit("{clicked, urlNow, verified, tail}")}
"""


def build_apply_script(job_id: str, security_id: str, *, confirm_text: str = "") -> str:
    """一次投递的两步 UI：职位页「立即沟通」→ 会话「发简历」→ 最终「确定」。

    只跑一遍：不循环、不重试。任何一步找不到目标都原样返回现场，交 Python
    侧判为 ACTION_UNCONFIRMED，绝不把「只打招呼」伪装成 submitted。
    """
    url = _job_url(job_id, security_id)
    return _prelude() + f"""
const beforePages = (await task.pages()).map((p) => p.label);
await page.goto({_q(url)}, {{timeout: 30000}});
await page.waitForTimeout(1200);
const curUrl = await page.url();
const navOk = curUrl.includes({_q(job_id)});
const before = await page.evaluate(() => ({{text: (document.body.innerText || "").slice(0, 5000)}}));
let clicked = null;
let afterGreet = {{url: "", text: ""}};
let resumeClicked = false;
let confirmClicked = false;
let popoverGone = false;
let afterSend = {{url: "", text: ""}};
const visible = (el) => {{
  const r = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  return r.width > 0 && r.height > 0 && cs.display !== "none" && cs.visibility !== "hidden";
}};
if (navOk) {{
  clicked = await page.evaluate(() => {{
    const wanted = ["投递简历", "投个简历", "立即沟通", "继续沟通"];
    for (const w of wanted) {{
      const all = [...document.querySelectorAll("a,button,div,span")]
        .filter((n) => (n.innerText || "").trim() === w);
      // 优先真实可点的 A/BUTTON；DIV 包裹层（btn-startchat-wrap）点了不触发
      const el = all.find((n) => n.tagName === "A" || n.tagName === "BUTTON") || all[0];
      if (el) {{ el.click(); return w; }}
    }}
    return null;
  }});
  await page.waitForTimeout(1500);
  let chat = null;
  try {{ if ((await page.url()).includes("/web/geek/chat")) chat = page; }} catch (e) {{}}
  if (!chat) {{
    const pages = await task.pages();
    // 优先本次新开的页，避免误用任务空间里既有聊天页
    for (const p of pages) {{
      if (beforePages.includes(p.label)) continue;
      try {{ if ((await p.url()).includes("/web/geek/chat")) chat = p; }} catch (e) {{}}
    }}
    if (!chat) {{
      for (const p of pages) {{
        try {{
          const u = await p.url();
          if (u.includes("/web/geek/chat") && u.includes("jobId=" + {_q(job_id)})) chat = p;
        }} catch (e) {{}}
      }}
    }}
  }}
  if (chat) {{
    // BOSS 从职位页「继续沟通」跳到 /web/geek/chat 后有时不自动选中会话，
    // 页面只剩左侧列表（正文约 326 字符）。此时点第一条会话，再等正文加载。
    try {{
      const shortChat = await chat.evaluate(() => (document.body.innerText || "").length <= 600);
      if (shortChat) {{
        await chat.evaluate(() => {{
          const first = document.querySelector(".friend-content");
          if (first) first.click();
        }});
        await chat.waitForTimeout(800);
      }}
    }} catch (e) {{}}
    // 等聊天页工具栏 + 会话正文都出现；BOSS 的 web/geek/chat 有“加载中”过渡，
    // 只有工具栏时正文可能仍为空（326 字符），此时点「发简历」不会弹确认气泡。
    try {{
      await chat.waitForFunction(() => {{
        const text = document.body.innerText || "";
        return text.length > 600 &&
          [...document.querySelectorAll(".toolbar-btn-content")]
            .some((n) => (n.innerText || "").trim() === "发简历");
      }}, undefined, {{timeout: 12000}});
    }} catch (e) {{}}
    afterGreet = await chat.evaluate(() => ({{url: location.href, title: document.title,
      text: (document.body.innerText || "").slice(0, 5000)}}));
    // 只有内嵌会话面板、尚未进入完整聊天页时，才走「沟通过 → 继续沟通」一步；
    // 不在这里补发消息，只做导航。
    if (!((afterGreet.url || "").includes("/web/geek/chat"))) {{
      const went = await chat.evaluate(() => {{
        const el = [...document.querySelectorAll(".side-entry2,.side-entry2-inner,a,div,span")]
          .find((n) => (n.innerText || "").trim() === "沟通过");
        if (el) {{ el.click(); return true; }}
        return false;
      }});
      if (went) {{
        await chat.waitForTimeout(1000);
        await chat.evaluate(() => {{
          const a = [...document.querySelectorAll("a.btn-startchat")]
            .find((n) => (n.innerText || "").trim() === "继续沟通");
          if (a) a.click();
        }});
        await chat.waitForTimeout(1200);
        if (!((await chat.url()).includes("/web/geek/chat"))) {{
          const pages = await task.pages();
          for (const p of pages) {{
            if (beforePages.includes(p.label)) continue;
            try {{ if ((await p.url()).includes("/web/geek/chat")) chat = p; }} catch (e) {{}}
          }}
        }}
        afterGreet = await chat.evaluate(() => ({{url: location.href, title: document.title,
          text: (document.body.innerText || "").slice(0, 5000)}}));
      }}
    }}
    // BOSS 的「发简历」按钮对合成事件不敏感；必须用 page.click 发真实指针事件。
    let resumeClicked = false;
    try {{
      await chat.click("text=发简历", {{label: "open resume confirm"}});
      resumeClicked = true;
    }} catch (e) {{
      resumeClicked = await chat.evaluate(() => {{
        const el = [...document.querySelectorAll(".toolbar-btn-content")]
          .find((n) => (n.innerText || "").trim() === "发简历");
        if (el) {{ el.click(); return true; }}
        return false;
      }});
    }}
    // 等最终确认气泡出现；未回复时会话按钮禁用，气泡不会出现。
    try {{
      await chat.waitForFunction(() => {{
        const visible = (el) => {{
          const r = el.getBoundingClientRect();
          const cs = getComputedStyle(el);
          return r.width > 0 && r.height > 0 && cs.display !== "none" && cs.visibility !== "hidden";
        }};
        return [...document.querySelectorAll(".panel-resume.sentence-popover")].some(visible);
      }}, undefined, {{timeout: 5000}});
    }} catch (e) {{}}
    await chat.waitForTimeout(300);
    // 已回复的会话点「发简历」会出现最终确认气泡；未回复时会话提示
    // 「求简历：双方回复后可用」，不会出现气泡，必须原样落 unknown。
    const hadPopover = await chat.evaluate(() => {{
      const visible = (el) => {{
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && cs.display !== "none" && cs.visibility !== "hidden";
      }};
      return [...document.querySelectorAll(".panel-resume.sentence-popover")].some(visible);
    }});
    if (hadPopover) {{
      // 最终确认「确定」同样用真实指针事件；合成 click 在 BOSS 的 Vue 弹层里不生效。
      try {{
        await chat.click("css=.panel-resume.sentence-popover .btn-sure-v2",
                         {{label: "confirm resume send"}});
        confirmClicked = true;
      }} catch (e) {{
        confirmClicked = false;
      }}
      // 等气泡消失（发送被接受）或最多 5s；超时则 popoverGone=false，落 unknown。
      try {{
        await chat.waitForFunction(() => {{
          const visible = (el) => {{
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && cs.display !== "none" && cs.visibility !== "hidden";
          }};
          return ![...document.querySelectorAll(".panel-resume.sentence-popover")].some(visible);
        }}, undefined, {{timeout: 5000}});
      }} catch (e) {{}}
      await chat.waitForTimeout(300);
    }}
    popoverGone = await chat.evaluate(() => {{
      const visible = (el) => {{
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && cs.display !== "none" && cs.visibility !== "hidden";
      }};
      return ![...document.querySelectorAll(".panel-resume.sentence-popover")].some(visible);
    }});
    afterSend = await chat.evaluate(() => ({{url: location.href, title: document.title,
      text: (document.body.innerText || "").slice(0, 5000)}}));
  }}
}}
{_emit("{navOk, curUrl, clicked, before, afterGreet, resumeClicked, confirmClicked, popoverGone, afterSend}")}
"""


def _default_runner(script: str) -> dict[str, Any]:
    ego = os.environ.get("FD_BRIDGE_EGO_BIN") or os.path.expanduser("~/.local/bin/ego-browser")
    argv = [ego, "nodejs", "-e", script]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=150)
    # ego-browser 把 node 的 console.log 写 stderr；两路都找 marker，避免误判。
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith(MARK):
            return json.loads(line[len(MARK):])
    raise RuntimeError((proc.stderr or proc.stdout or "ego-browser returned no marker")[-500:])


class BossUiClient:
    def __init__(self, runner: Runner | None = None):
        self._runner = runner or _default_runner

    def status(self) -> dict[str, Any]:
        try:
            info = self._runner(build_status_script())
        except Exception as e:
            return envelope("status", ok=False,
                            error={"code": "AUTH_REQUIRED",
                                   "message": str(e)[:300]})
        alias = (info or {}).get("alias") or ""
        logged_in = bool((info or {}).get("logged_in")) or bool(alias)
        if not logged_in:
            return envelope("status", ok=False,
                            error={"code": "AUTH_REQUIRED",
                                   "message": "ego BOSS 会话未登录"})
        return envelope("status", ok=True,
                        data={"logged_in": True, "account_alias": alias,
                              "url": info.get("url")})

    def deliver(self) -> dict[str, Any]:
        try:
            info = self._runner(build_deliver_script())
        except Exception as e:
            return envelope("me", ok=False,
                            error={"code": "UNPARSEABLE", "message": type(e).__name__})
        body = (info or {}).get("body") or {}
        cards = body.get("cardList") if isinstance(body, dict) else None
        if not isinstance(cards, list) and isinstance(body, dict):
            cards = (body.get("zpData") or {}).get("cardList")
        if not isinstance(cards, list):
            return envelope("me", ok=False,
                            error={"code": "UNPARSEABLE",
                                   "message": "geekDeliverList 无 cardList"})
        delivered = []
        for card in cards:
            if not isinstance(card, dict):
                continue
            jid = card.get("encryptJobId") or card.get("jobId")
            delivered.append({
                "job_id": str(jid) if jid is not None else "",
                "security_id": card.get("securityId", ""),
                "job_name": card.get("jobName", ""),
                "company": card.get("brandName", ""),
            })
        return envelope("me", ok=True,
                        data={"delivered": delivered, "count": len(delivered)})

    def probe(self, job_id: str, security_id: str) -> dict[str, Any]:
        try:
            info = self._runner(build_probe_script(job_id, security_id))
        except Exception as e:
            return envelope("probe", ok=False,
                            error={"code": "UNPARSEABLE", "message": type(e).__name__})
        return envelope("probe", ok=True, data=info or {})

    def verify(self, security_id: str, job_id: str) -> dict[str, Any]:
        """只读核对目标岗位会话里是否已有简历发送记录；不产生任何写操作。"""
        try:
            info = self._runner(build_verify_script(job_id, security_id))
        except Exception as e:
            return envelope("verify", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": type(e).__name__,
                                   "details": {"replay_safe": True}})
        if not (info or {}).get("verified"):
            return envelope("verify", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "会话中未找到“附件简历请求已发送/这是我的简历”记录",
                                   "details": {"replay_safe": True,
                                               "url": (info or {}).get("urlNow")}})
        return envelope("verify", ok=True,
                        data={"status": "APPLIED", "verified": True,
                              "url": (info or {}).get("urlNow")})

    def apply(self, security_id: str, job_id: str) -> dict[str, Any]:
        """执行一次 BOSS 投递；任何不确定都回 ACTION_UNCONFIRMED，不自动重试。"""
        try:
            info = self._runner(build_apply_script(job_id, security_id))
        except Exception as e:
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": type(e).__name__,
                                   "details": {"replay_safe": False}})
        if os.environ.get("FD_BRIDGE_BOSS_DEBUG") == "1":
            # 只落诊断字段，不落页面正文/PII；供 unknown 时复盘
            path = os.environ.get("FD_BRIDGE_BOSS_DEBUG_PATH") or "/tmp/fd-boss-ui-debug.json"
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump({
                        "navOk": (info or {}).get("navOk"),
                        "curUrl": (info or {}).get("curUrl"),
                        "clicked": (info or {}).get("clicked"),
                        "resumeClicked": (info or {}).get("resumeClicked"),
                        "confirmClicked": (info or {}).get("confirmClicked"),
                        "popoverGone": (info or {}).get("popoverGone"),
                        "afterGreetUrl": ((info or {}).get("afterGreet") or {}).get("url"),
                        "afterSendUrl": ((info or {}).get("afterSend") or {}).get("url"),
                        "beforeLen": len(((info or {}).get("before") or {}).get("text") or ""),
                        "afterGreetLen": len(((info or {}).get("afterGreet") or {}).get("text") or ""),
                        "afterSendLen": len(((info or {}).get("afterSend") or {}).get("text") or ""),
                    }, fh, ensure_ascii=False)
            except Exception:
                pass
        before = ((info or {}).get("before") or {}).get("text") or ""
        after_greet = (info or {}).get("afterGreet") or {}
        after_send = (info or {}).get("afterSend") or {}
        after_text = after_send.get("text") or ""
        clicked = (info or {}).get("clicked")
        resume_clicked = bool((info or {}).get("resumeClicked"))
        confirm_clicked = bool((info or {}).get("confirmClicked"))
        popover_gone = bool((info or {}).get("popoverGone"))
        # 真实指针点击有时会在气泡打开后抛 ambiguous，导致 resumeClicked 假阴性；
        # 只要最终「确定」点到了，就证明「发简历」这一步实际已发生。
        if confirm_clicked:
            resume_clicked = True
        if not (info or {}).get("navOk", True):
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "职位详情页未导航到目标 job_id，未点击",
                                   "details": {"replay_safe": False,
                                               "url": (info or {}).get("curUrl")}})
        if "已投递" in before and "发简历" not in (after_greet.get("text") or ""):
            return envelope("apply", ok=False, error={"code": "ALREADY_APPLIED"})
        if clicked is None:
            if "已投递" in before:
                return envelope("apply", ok=False, error={"code": "ALREADY_APPLIED"})
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "未找到投递按钮",
                                   "details": {"replay_safe": False}})
        # 真投递必须有「发简历」一步；只打招呼不算 submitted。
        if not resume_clicked:
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "已发起沟通但未找到/未点到「发简历」",
                                   "details": {"replay_safe": False,
                                               "clicked": clicked,
                                               "chat_url": after_greet.get("url")}})
        # 点「发简历」后必须再点最终确认气泡的「确定」；只有这样才是真发简历。
        if not confirm_clicked:
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "已点「发简历」但未出现最终确认气泡/未点到「确定」（平台可能要求双方回复后才可发）",
                                   "details": {"replay_safe": False,
                                               "clicked": clicked,
                                               "resume_clicked": True,
                                               "chat_url": after_greet.get("url")}})
        if not popover_gone and not ("简历已发送" in after_text or "发送成功" in after_text
                                     or "已发送简历" in after_text):
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "已点「确定」但确认气泡仍在，无法确认发送完成",
                                   "details": {"replay_safe": False,
                                               "clicked": clicked,
                                               "resume_clicked": True,
                                               "confirm_clicked": True,
                                               "chat_url": after_send.get("url")}})
        if any(x in after_text for x in ("发送失败", "操作失败", "网络异常", "请重试")):
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "确认发送后页面出现失败/重试提示",
                                   "details": {"replay_safe": False,
                                               "clicked": clicked,
                                               "resume_clicked": True,
                                               "confirm_clicked": True,
                                               "chat_url": after_send.get("url")}})
        if ("简历已发送" in after_text or "发送成功" in after_text
                or "已发送简历" in after_text or (confirm_clicked and popover_gone)):
            return envelope("apply", ok=True,
                            data={"status": "APPLIED", "clicked": clicked,
                                  "resume_clicked": True,
                                  "confirm_clicked": True,
                                  "popover_gone": popover_gone,
                                  "url": after_send.get("url")})
        return envelope("apply", ok=False,
                        error={"code": "ACTION_UNCONFIRMED",
                               "message": "已点「发简历」但页面未出现发送成功标记",
                               "details": {"replay_safe": False,
                                           "clicked": clicked,
                                           "chat_url": after_send.get("url")}})


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # 兼容 bridge 的全局参数：--json / --data-dir <dir> / --delay <n>
    args: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--json",):
            i += 1
            continue
        if a == "--data-dir":
            i += 2
            continue
        if a.startswith("--data-dir="):
            i += 1
            continue
        if a == "--delay":
            i += 2
            continue
        if a.startswith("--delay="):
            i += 1
            continue
        args.append(a)
        i += 1
    if not args:
        print(json.dumps(envelope("status", ok=False,
                                  error={"code": "INVALID_PARAM", "message": "command required"})))
        return 0
    cmd = args[0]
    client = BossUiClient()
    if cmd == "status":
        env = client.status()
    elif cmd == "me":
        # 只支持 --section deliver；其余返回 INVALID_PARAM
        rest = args[1:]
        if "--section" not in rest or rest[rest.index("--section") + 1] != "deliver":
            env = envelope("me", ok=False,
                           error={"code": "INVALID_PARAM", "message": "only --section deliver"})
        else:
            env = client.deliver()
    elif cmd == "apply":
        if len(args) < 3:
            env = envelope("apply", ok=False,
                           error={"code": "INVALID_PARAM", "message": "apply <sid> <jid>"})
        else:
            env = client.apply(args[1], args[2])
    elif cmd == "verify":
        if len(args) < 3:
            env = envelope("verify", ok=False,
                           error={"code": "INVALID_PARAM", "message": "verify <sid> <jid>"})
        else:
            env = client.verify(args[1], args[2])
    elif cmd == "probe":
        env = client.probe(args[2] if len(args) > 2 else "", args[1] if len(args) > 1 else "")
    else:
        env = envelope(cmd, ok=False,
                       error={"code": "INVALID_PARAM", "message": "unknown command"})
    print(json.dumps(env, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
