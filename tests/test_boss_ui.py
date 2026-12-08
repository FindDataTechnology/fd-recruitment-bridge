"""§8.7 BOSS UI 执行器单测：七键信封、只点一次、unknown 不重试、已投识别。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fd_recruitment_bridge import boss_ui


def _env(keys=None):
    return set(keys or boss_ui.ENVELOPE_KEYS)


def test_status_logged_in_and_logged_out():
    ok = boss_ui.BossUiClient(lambda s: {"alias": "scscs", "url": "u"})
    env = ok.status()
    assert set(env) == _env() and env["ok"] is True
    assert env["data"]["account_alias"] == "scscs"

    out = boss_ui.BossUiClient(lambda s: {"alias": ""}).status()
    assert out["ok"] is False and out["error"]["code"] == "AUTH_REQUIRED"


def test_deliver_maps_card_list():
    payload = {"status": 200, "body": {"cardList": [
        {"encryptJobId": "abc", "securityId": "sid", "jobName": "SRE", "brandName": "X"},
    ]}}
    env = boss_ui.BossUiClient(lambda s: payload).deliver()
    assert set(env) == _env() and env["ok"] is True
    assert env["data"]["delivered"][0] == {
        "job_id": "abc", "security_id": "sid", "job_name": "SRE", "company": "X"}


def test_apply_already_applied_never_clicks():
    calls = {"n": 0}

    def runner(script):
        calls["n"] += 1
        return {"clicked": None, "before": {"text": "该职位已投递"},
                "afterGreet": {"url": "u", "text": "该职位已投递"},
                "resumeClicked": False,
                "afterSend": {"url": "u", "text": "该职位已投递"}}

    env = boss_ui.BossUiClient(runner).apply("sid", "jid")
    assert env["ok"] is False and env["error"]["code"] == "ALREADY_APPLIED"
    assert calls["n"] == 1  # 只观察一次，未重复点击


def test_apply_submitted_only_on_visible_success():
    def runner(script):
        return {"clicked": "立即沟通", "before": {"text": "职位详情"},
                "afterGreet": {"url": "https://www.zhipin.com/web/geek/chat",
                               "text": "聊天\n发简历"},
                "resumeClicked": True, "confirmClicked": True, "popoverGone": True,
                "afterSend": {"url": "https://www.zhipin.com/web/geek/chat",
                              "text": "简历已发送，等待对方回复"}}

    env = boss_ui.BossUiClient(runner).apply("sid", "jid")
    assert env["ok"] is True and env["data"]["status"] == "APPLIED"


def test_apply_final_confirm_popover_is_required():
    """只点「发简历」不点最终「确定」→ unknown；未回复岗位的按钮就是这种状态。"""
    def runner(script):
        return {"clicked": "继续沟通", "before": {"text": "职位详情"},
                "afterGreet": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天\n发简历"},
                "resumeClicked": True, "confirmClicked": False, "popoverGone": True,
                "afterSend": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天\n发简历"}}

    env = boss_ui.BossUiClient(runner).apply("sid", "jid")
    assert env["ok"] is False and env["error"]["code"] == "ACTION_UNCONFIRMED"
    assert env["error"]["details"]["resume_clicked"] is True


def test_apply_confirm_popover_gone_counts_as_applied():
    """点「确定」且气泡消失即视为真实发送；不依赖页面出现特定成功文案。"""
    def runner(script):
        return {"clicked": "继续沟通", "before": {"text": "职位详情"},
                "afterGreet": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天\n发简历"},
                "resumeClicked": True, "confirmClicked": True, "popoverGone": True,
                "afterSend": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天\n您好"}}

    env = boss_ui.BossUiClient(runner).apply("sid", "jid")
    assert env["ok"] is True and env["data"]["confirm_clicked"] is True
    assert env["data"]["popover_gone"] is True


def test_apply_confirm_true_overrides_resume_flag_false_negative():
    """真实指针点击「发简历」可能在气泡打开后抛 ambiguous，resumeClicked 假阴性；
    但「确定」点到即证明发简历已发生，不能因此落 unknown。"""
    def runner(script):
        return {"clicked": "继续沟通", "before": {"text": "职位详情"},
                "afterGreet": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天\n发简历"},
                "resumeClicked": False, "confirmClicked": True, "popoverGone": True,
                "afterSend": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天\n简历"}}

    env = boss_ui.BossUiClient(runner).apply("sid", "jid")
    assert env["ok"] is True and env["data"]["status"] == "APPLIED"


def test_apply_greeting_is_unconfirmed_not_submitted():
    def runner(script):
        return {"clicked": "立即沟通", "before": {"text": "职位详情"},
                "afterGreet": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天"},
                "resumeClicked": False,
                "afterSend": {"url": "https://www.zhipin.com/web/geek/chat", "text": "聊天"}}

    env = boss_ui.BossUiClient(runner).apply("sid", "jid")
    assert env["ok"] is False and env["error"]["code"] == "ACTION_UNCONFIRMED"
    assert env["error"]["details"]["replay_safe"] is False


def test_apply_exception_is_unconfirmed_and_runner_called_once():
    calls = {"n": 0}

    def runner(script):
        calls["n"] += 1
        raise TimeoutError("ego timeout")

    env = boss_ui.BossUiClient(runner).apply("sid", "jid")
    assert env["ok"] is False and env["error"]["code"] == "ACTION_UNCONFIRMED"
    assert env["error"]["details"]["replay_safe"] is False
    assert calls["n"] == 1


def test_verify_marks_applied_only_on_recorded_message():
    ok = boss_ui.BossUiClient(lambda s: {"verified": True, "urlNow": "chat"}).verify("sid", "jid")
    assert ok["ok"] is True and ok["data"]["status"] == "APPLIED"

    missing = boss_ui.BossUiClient(lambda s: {"verified": False, "urlNow": "chat"}).verify("sid", "jid")
    assert missing["ok"] is False and missing["error"]["code"] == "ACTION_UNCONFIRMED"
    assert missing["error"]["details"]["replay_safe"] is True


def test_main_accepts_bridge_global_flags(monkeypatch, capsys):
    seen = {}

    class Fake:
        def __init__(self):
            pass

        def status(self):
            seen["status"] = True
            return boss_ui.envelope("status", ok=True, data={"logged_in": True})

    monkeypatch.setattr(boss_ui, "BossUiClient", Fake)
    rc = boss_ui.main(["--json", "--data-dir", "/tmp/x", "--delay", "45", "status"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and seen.get("status") is True
    assert set(out) == _env() and out["ok"] is True
