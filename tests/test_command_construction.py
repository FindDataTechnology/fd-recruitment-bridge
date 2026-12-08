"""§4 + §5 命令构造单测：argv 数组形状、注入闸、信封校验、领英表单映射。

不启动子进程、不连网络。runner / transport 为假对象。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from fd_recruitment_bridge import adapters

FIXTURES = Path(__file__).parent.parent / "fixtures"


def envelope(**over) -> dict:
    env = {"ok": True, "schema_version": "1.0", "command": "apply", "data": {},
           "pagination": None, "error": None, "hints": []}
    env.update(over)
    return env


# --- §4.1 BOSS apply argv ---------------------------------------------------

class BossApplyArgv(unittest.TestCase):

    def test_basic_shape(self):
        argv = adapters.build_boss_argv("boss", "/data", "sec1", "job1")
        self.assertEqual(argv, [
            "boss", "--json", "--data-dir", "/data",
            "apply", "sec1", "job1",
        ])

    def test_all_string_elements(self):
        argv = adapters.build_boss_argv("/usr/bin/boss", "/tmp", "s", "j")
        self.assertTrue(all(isinstance(v, str) for v in argv))

    def test_delay_within_bounds(self):
        for d in (30, 45, 60):
            argv = adapters.build_boss_argv("boss", "/d", "s", "j", delay=d)
            self.assertIn("--delay", argv)
            self.assertIn(str(d), argv)
        for d in (0, 29, 61, -1):
            with self.subTest(delay=d), self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/d", "s", "j", delay=d)

    def test_no_delay_by_default(self):
        argv = adapters.build_boss_argv("boss", "/d", "s", "j")
        self.assertNotIn("--delay", argv)

    def test_id_injection_blocked(self):
        common_bad = ("", None, "a b", "a;rm", "a\\b", "a\nb", "a\tb",
                      "a$b", "a`b", "a|b")
        security_bad = common_bad + ("a/b", "a+b", "a" * 257)
        job_bad = common_bad + ("a" * 65, "a/b")
        for val in security_bad:
            with self.subTest(field="security_id", val=val), \
                 self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/d", val, "j")
        for val in job_bad:
            with self.subTest(field="job_id", val=val), \
                 self.assertRaises(ValueError):
                adapters.build_boss_argv("boss", "/d", "s", val)

    def test_valid_ids_accepted(self):
        for val in ("a", "abc123", "job_1", "sec-1", "x" * 64, "A-Z_9"):
            adapters.build_boss_argv("boss", "/d", val, val)
        # 真实 BOSS securityId 是长 base64url（含 ~），必须放行
        sec = "10NG2Givc2cLP-d1_0svS0c8rS53RMvV-N7MvIzheG_FOWB1VjAuVO2JQOCzsR_tI02PbbW18VVRl2maLvzad5-WeLdMAtHaoBUFF6UI-Y4W9iO4FIYF"
        adapters.build_boss_argv("boss", "/d", sec, "7ebc7dac06c7189b0nx73dy4EFFU")


# --- §4.2 precheck / deliver commands ---------------------------------------

class BossReadCommands(unittest.TestCase):

    def test_status_argv_shape(self):
        argv = adapters.boss_status_argv("boss", "/data")
        self.assertEqual(argv, ["boss", "--json", "--data-dir", "/data", "status"])

    def test_deliver_argv_shape(self):
        argv = adapters.boss_deliver_argv("boss", "/data")
        self.assertEqual(argv, [
            "boss", "--json", "--data-dir", "/data", "me", "--section", "deliver",
        ])

    def test_no_forbidden_verbs(self):
        for argv in (adapters.boss_status_argv("boss", "/d"),
                     adapters.boss_deliver_argv("boss", "/d"),
                     adapters.build_boss_argv("boss", "/d", "s", "j")):
            joined = " ".join(argv)
            for verb in ("batch-greet", "greet", "exchange", "chat", "connect"):
                self.assertNotIn(verb, joined)


# --- §4.3 envelope parsing --------------------------------------------------

class EnvelopeParser(unittest.TestCase):

    def test_str_input_parsed(self):
        env = adapters.parse_envelope(json.dumps(envelope()))
        self.assertEqual(set(env), adapters.ENVELOPE_KEYS)

    def test_dict_input_accepted(self):
        env = adapters.parse_envelope(envelope())
        self.assertEqual(env["ok"], True)

    def test_missing_key_rejected(self):
        with self.assertRaises(ValueError):
            adapters.parse_envelope({"ok": True})

    def test_not_json_rejected(self):
        with self.assertRaises(ValueError):
            adapters.parse_envelope("not json")

    def test_non_dict_rejected(self):
        with self.assertRaises(ValueError):
            adapters.parse_envelope([1, 2, 3])

    def test_extra_keys_accepted(self):
        env = envelope(extra="x")
        parsed = adapters.parse_envelope(json.dumps(env))
        self.assertEqual(parsed["extra"], "x")


# --- §4.4 outcome mapping matrix -------------------------------------------

class BossOutcomeMatrix(unittest.TestCase):

    def test_submitted(self):
        self.assertEqual(adapters.map_boss_outcome(envelope()),
                         ("submitted", None))

    def test_already_applied(self):
        e = envelope(ok=False, error={"code": "ALREADY_APPLIED"})
        self.assertEqual(adapters.map_boss_outcome(e), ("already_applied", None))
        e2 = envelope(ok=False, data={"status": "ALREADY_APPLIED"})
        self.assertEqual(adapters.map_boss_outcome(e2), ("already_applied", None))

    def test_blocked(self):
        for code in ("ACCOUNT_RISK", "ENVIRONMENT_RISK",
                      "ENVIRONMENT_RISK_LOCKED", "RATE_LIMITED"):
            with self.subTest(code=code):
                e = envelope(ok=False, error={"code": code})
                self.assertEqual(adapters.map_boss_outcome(e), ("blocked", code))

    def test_unknown(self):
        self.assertEqual(adapters.map_boss_outcome(
            envelope(ok=False, error={"code": "ACTION_UNCONFIRMED"})),
            ("unknown", "ACTION_UNCONFIRMED"))
        self.assertEqual(adapters.map_boss_outcome(
            envelope(ok=False, error={"code": "X", "details": {"replay_safe": False}})),
            ("unknown", "X"))
        self.assertEqual(adapters.map_boss_outcome(
            envelope(ok=False, error={"code": "UNKNOWN"})),
            ("unknown", "UNKNOWN"))

    def test_failed(self):
        self.assertEqual(adapters.map_boss_outcome(
            envelope(ok=False, error={"code": "INVALID_PARAM"})),
            ("failed", "INVALID_PARAM"))


# --- §4.2 precheck mapping ---------------------------------------------------

class BossPrecheck(unittest.TestCase):

    def test_ok_passes(self):
        self.assertIsNone(adapters.map_boss_precheck(envelope()))

    def test_auth_required(self):
        self.assertEqual(adapters.map_boss_precheck(
            envelope(ok=False, error={"code": "AUTH_REQUIRED"})), "auth_required")
        self.assertEqual(adapters.map_boss_precheck(
            envelope(ok=False, error={"code": "AUTH_EXPIRED"})), "auth_required")

    def test_blocked_risk(self):
        self.assertEqual(adapters.map_boss_precheck(
            envelope(ok=False, error={"code": "ENVIRONMENT_RISK_LOCKED"})),
            "blocked_risk")


# --- §4.7 delivered job ids -------------------------------------------------

class DeliveredJobIds(unittest.TestCase):

    def test_extracts_ids(self):
        env = envelope(data={"delivered": [
            {"job_id": "j1"}, {"job_id": "j2"},
        ]})
        self.assertEqual(adapters.delivered_job_ids(env), {"j1", "j2"})

    def test_empty_delivered(self):
        self.assertEqual(adapters.delivered_job_ids(envelope()), set())

    def test_missing_delivered_key(self):
        env = envelope(data={})
        self.assertEqual(adapters.delivered_job_ids(env), set())

    def test_non_list_delivered(self):
        env = envelope(data={"delivered": "not-a-list"})
        self.assertEqual(adapters.delivered_job_ids(env), set())

    def test_items_without_job_id(self):
        env = envelope(data={"delivered": [{"foo": "bar"}]})
        self.assertEqual(adapters.delivered_job_ids(env), set())


# --- §5.2 linkedin form field mapping ---------------------------------------

class LinkedInFormMapping(unittest.TestCase):

    def test_easy_apply_form_maps_fields(self):
        form = json.loads((FIXTURES / "easy-apply-form.json").read_text())
        view = adapters.linkedin_form_view(form)
        self.assertEqual(view["apply_type"], "easy_apply")
        self.assertTrue(view["complete"])
        self.assertIsInstance(view["fields"], list)
        self.assertGreater(len(view["fields"]), 0)
        for f in view["fields"]:
            self.assertIn("label", f)
            self.assertIn("type", f)
            self.assertIn("required", f)
            self.assertIn("options", f)

    def test_field_required_is_bool(self):
        form = json.loads((FIXTURES / "easy-apply-form.json").read_text())
        view = adapters.linkedin_form_view(form)
        for f in view["fields"]:
            self.assertIsInstance(f["required"], bool)

    def test_preview_ready_only_for_complete_easy_apply(self):
        form = json.loads((FIXTURES / "easy-apply-form.json").read_text())
        self.assertEqual(adapters.map_linkedin_preview(form), ("ready", None))

    def test_preview_applied_already(self):
        self.assertEqual(adapters.map_linkedin_preview(
            {"apply": {"type": "applied"}}), ("already_applied", None))

    def test_preview_closed(self):
        self.assertEqual(adapters.map_linkedin_preview(
            {"apply": {"type": "closed"}}), ("closed", None))

    def test_preview_external_unsupported(self):
        self.assertEqual(adapters.map_linkedin_preview(
            {"apply": {"type": "external"}}), ("external_apply_not_supported", None))

    def test_preview_incomplete_form(self):
        self.assertEqual(adapters.map_linkedin_preview(
            {"apply": {"type": "easy_apply"}, "form": {"complete": False}}),
            ("needs_manual_review", "form_incomplete"))

    def test_preview_unknown_type(self):
        view = adapters.linkedin_form_view(
            {"apply": {"type": "mystery"}, "form": {"complete": True}})
        self.assertEqual(view["apply_type"], "mystery")
        self.assertEqual(adapters.map_linkedin_preview(
            {"apply": {"type": "mystery"}, "form": {"complete": True}}),
            ("needs_manual_review", "unknown_apply_type"))

    def test_empty_form_returns_safe_defaults(self):
        view = adapters.linkedin_form_view({})
        self.assertEqual(view["apply_type"], "unknown")
        self.assertEqual(view["fields"], [])
        self.assertFalse(view["complete"])


# --- §5.5 write tool allowlist ----------------------------------------------

class LinkedInWriteAllowlist(unittest.TestCase):

    def test_only_submit_allowed(self):
        adapters.assert_linkedin_write_allowed("submit_easy_apply")

    def test_every_forbidden_tool_blocked(self):
        for name in adapters.LINKEDIN_FORBIDDEN_WRITE_TOOLS:
            with self.subTest(tool=name), self.assertRaises(
                    adapters.ToolNotAllowed):
                adapters.assert_linkedin_write_allowed(name)

    def test_allowlist_size_is_exactly_one(self):
        self.assertEqual(len(adapters.LINKEDIN_ALLOWED_WRITE_TOOLS), 1)


if __name__ == "__main__":
    unittest.main()