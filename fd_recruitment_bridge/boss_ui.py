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
await page.goto("https://www.zhipin.com/web/geek/chat", {{timeout: 25000}});
await page.waitForTimeout(800);
const info = await page.evaluate(() => {{
  const a = document.querySelector('a[href*="header-username"]');
  return {{url: location.href, title: document.title,
           alias: (a && a.innerText || "").trim(),
           text: (document.body.innerText || "").slice(0, 500)}};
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


def build_apply_script(job_id: str, security_id: str, *, confirm_text: str = "") -> str:
    """点到为止：只点击第一个匹配按钮；是否二次确认由 confirm_text 决定。

    `confirm_text` 为空表示只点主按钮（由 Python 侧下一步观察决定是否继续）。
    """
    url = _job_url(job_id, security_id)
    return _prelude() + f"""
await page.goto({_q(url)}, {{timeout: 30000}});
await page.waitForTimeout(1200);
const before = await page.evaluate(() => ({{text: (document.body.innerText || "").slice(0, 4000)}}));
const wanted = ["投递简历", "投个简历", "立即沟通", "继续沟通"];
const clicked = await page.evaluate((wanted) => {{
  const nodes = [...document.querySelectorAll("a,button,span,div")];
  for (const w of wanted) {{
    const el = nodes.find((n) => (n.innerText || "").trim() === w);
    if (el) {{ el.click(); return w; }}
  }}
  return null;
}}, wanted);
await page.waitForTimeout(1200);
const after = await page.evaluate(() => ({{url: location.href, title: document.title,
  text: (document.body.innerText || "").slice(0, 4000)}}));
{_emit("{clicked, before, after}")}
"""


def _default_runner(script: str) -> dict[str, Any]:
    ego = os.environ.get("FD_BRIDGE_EGO_BIN") or os.path.expanduser("~/.local/bin/ego-browser")
    argv = [ego, "nodejs", "-e", script]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=150)
    out = proc.stdout or ""
    for line in reversed(out.splitlines()):
        if line.startswith(MARK):
            return json.loads(line[len(MARK):])
    raise RuntimeError((proc.stderr or out or "ego-browser returned no marker")[-500:])


class BossUiClient:
    def __init__(self, runner: Runner | None = None):
        self._runner = runner or _default_runner

    def status(self) -> dict[str, Any]:
        try:
            info = self._runner(build_status_script())
        except Exception as e:
            return envelope("status", ok=False,
                            error={"code": "AUTH_REQUIRED", "message": type(e).__name__})
        alias = (info or {}).get("alias") or ""
        if not alias:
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

    def apply(self, security_id: str, job_id: str) -> dict[str, Any]:
        """执行一次 BOSS 投递；任何不确定都回 ACTION_UNCONFIRMED，不自动重试。"""
        try:
            info = self._runner(build_apply_script(job_id, security_id))
        except Exception as e:
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": type(e).__name__,
                                   "details": {"replay_safe": False}})
        before = ((info or {}).get("before") or {}).get("text") or ""
        after = ((info or {}).get("after") or {})
        after_text = after.get("text") or ""
        clicked = (info or {}).get("clicked")
        if "已投递" in before and "投递成功" not in after_text:
            return envelope("apply", ok=False,
                            error={"code": "ALREADY_APPLIED"})
        if clicked is None:
            if "已投递" in before:
                return envelope("apply", ok=False, error={"code": "ALREADY_APPLIED"})
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "未找到投递按钮",
                                   "details": {"replay_safe": False}})
        if "投递成功" in after_text or "已投递" in after_text:
            return envelope("apply", ok=True,
                            data={"status": "APPLIED", "clicked": clicked,
                                  "url": after.get("url")})
        if clicked in ("立即沟通", "继续沟通") or "/web/geek/chat" in (after.get("url") or ""):
            # 打招呼/进入会话不等于投递成功；不把它伪装成 submitted。
            return envelope("apply", ok=False,
                            error={"code": "ACTION_UNCONFIRMED",
                                   "message": "已进入沟通会话，未观察到投递成功标记",
                                   "details": {"replay_safe": False,
                                               "clicked": clicked}})
        return envelope("apply", ok=False,
                        error={"code": "ACTION_UNCONFIRMED",
                               "message": "页面未出现可确认的成功标记",
                               "details": {"replay_safe": False,
                                           "clicked": clicked}})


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
    elif cmd == "probe":
        env = client.probe(args[2] if len(args) > 2 else "", args[1] if len(args) > 1 else "")
    else:
        env = envelope(cmd, ok=False,
                       error={"code": "INVALID_PARAM", "message": "unknown command"})
    print(json.dumps(env, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
