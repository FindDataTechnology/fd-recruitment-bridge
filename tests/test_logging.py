"""logging.py 单测：滚动、PII 脱敏、默认路径。"""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from fd_recruitment_bridge.logging import (
    PIIMaskingFilter,
    SafeRotatingFileHandler,
    setup_logging,
    _default_log_path,
)


def _clean_logger(name: str = "fd_recruitment_bridge") -> logging.Logger:
    """清理 logger 的 handlers，避免 pytest log capture 干扰。"""
    logger = logging.getLogger(name)
    for h in logger.handlers[:]:
        logger.removeHandler(h)
        h.close()
    logger.propagate = True
    return logger


class TestDefaultLogPath:
    def test_default_path_format(self):
        path = _default_log_path()
        assert path.name == "bridge.log"
        assert "fd-recruitment-bridge" in str(path)
        assert ".local" in str(path)
        assert "state" in str(path)


class TestPIIMaskingFilter:
    def test_phone_masking(self):
        f = PIIMaskingFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "phone: 13812345678", (), None)
        f.filter(record)
        assert "138****5678" in record.msg
        assert "13812345678" not in record.msg

    def test_email_masking(self):
        f = PIIMaskingFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "email: user@example.com", (), None)
        f.filter(record)
        assert "use***@example.com" in record.msg
        assert "user@example.com" not in record.msg

    def test_short_email_masking(self):
        f = PIIMaskingFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "email: a@b.com", (), None)
        f.filter(record)
        assert "a***@b.com" in record.msg
        assert "a@b.com" not in record.msg

    def test_args_dict_masking(self):
        f = PIIMaskingFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "msg", {"phone": "13812345678", "email": "a@b.com"}, None)
        f.filter(record)
        assert record.args["phone"] == "138****5678"
        assert record.args["email"] == "a***@b.com"

    def test_args_tuple_masking(self):
        f = PIIMaskingFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "%s %s", ("13812345678", "user@example.com"), None)
        f.filter(record)
        assert record.args[0] == "138****5678"
        assert record.args[1] == "use***@example.com"


class TestSafeRotatingFileHandler:
    def test_rollover_no_crash_on_missing_backup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "test.log"
            handler = SafeRotatingFileHandler(log_path, maxBytes=100, backupCount=3)
            logger = logging.getLogger("test_rollover")
            logger.setLevel(logging.INFO)
            logger.addHandler(handler)
            # 写入大量日志触发多次滚动
            for i in range(500):
                logger.info("x" * 100)
            handler.close()
            # 不应抛出异常，文件应存在
            assert log_path.exists() or any(log_path.parent.glob("test.log*"))


class TestSetupLogging:
    def test_creates_log_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            _clean_logger()
            logger = setup_logging(tmpdir, level=logging.DEBUG)
            logger.info("test message")
            log_file = Path(tmpdir) / "logs" / "bridge.log"
            assert log_file.exists()
            content = log_file.read_text()
            assert "test message" in content

    def test_pii_masking_in_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            _clean_logger()
            logger = setup_logging(tmpdir, level=logging.DEBUG)
            logger.info("user phone 13812345678 email test@example.com")
            log_file = Path(tmpdir) / "logs" / "bridge.log"
            content = log_file.read_text()
            assert "138****5678" in content
            assert "13812345678" not in content
            assert "tes***@example.com" in content
            assert "test@example.com" not in content

    def test_idempotent_setup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            _clean_logger()
            logger1 = setup_logging(tmpdir)
            logger2 = setup_logging(tmpdir)
            assert logger1 is logger2
            assert len(logger1.handlers) == 2  # file + stderr

    def test_default_path_when_no_data_dir(self):
        # 只验证不报错，不写真实 home 目录
        import os
        old_home = os.environ.get("HOME")
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.environ["HOME"] = tmpdir
                _clean_logger()
                logger = setup_logging(None, level=logging.DEBUG)
                logger.info("test")
                log_file = Path(tmpdir) / ".local" / "state" / "fd-recruitment-bridge" / "bridge.log"
                assert log_file.exists()
        finally:
            if old_home:
                os.environ["HOME"] = old_home


if __name__ == "__main__":
    import unittest
    unittest.main()
