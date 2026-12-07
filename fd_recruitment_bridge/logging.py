"""本地滚动日志：10MB × 3，PII 脱敏（手机号/邮箱/答案值/Cookie/token）。"""
from __future__ import annotations

import logging
import logging.handlers
import os
import re
from pathlib import Path


# PII 脱敏正则
PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")  # 中国手机号
EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
# answers 字段值、cookie、token 等通用键值对脱敏
# 匹配 "key": "value" 中 value 部分，键名包含敏感词时脱敏
SENSITIVE_KEYS = frozenset({
    "phone", "mobile", "tel", "email", "mail",
    "answer", "answers", "why", "reason", "content", "text", "message",
    "cookie", "cookies", "token", "access_token", "refresh_token", "auth_token",
    "authorization", "password", "passwd", "secret", "key", "api_key",
    "confirmation_token", "payload_hash", "lease_id",
})

# JSON 键值对："sensitive_key": "value" → "sensitive_key": "***MASKED***"
_SENSITIVE_KV_RE = re.compile(
    r'([{,]\s*"(' + "|".join(SENSITIVE_KEYS) + r')"\s*:\s*)"[^"]*"',
    re.IGNORECASE,
)
# Cookie header: Cookie: name=value → Cookie: name=***
_COOKIE_HEADER_RE = re.compile(
    r'(Cookie:\s+)([^\r\n]+)', re.IGNORECASE)
# Bearer token: Bearer xxxx → Bearer ***
_BEARER_RE = re.compile(r'(Bearer\s+)([A-Za-z0-9._\-]+)', re.IGNORECASE)


class PIIMaskingFilter(logging.Filter):
    """日志记录脱敏过滤器：对 msg 和 args 中的敏感字段做打码。"""

    def filter(self, record: logging.LogRecord) -> bool:
        # 脱敏 record.msg
        if isinstance(record.msg, str):
            record.msg = self._mask_pii(record.msg)
        # 脱敏 record.args
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._mask_pii(v) if isinstance(v, str) else v
                               for k, v in record.args.items()}
            elif isinstance(record.args, (list, tuple)):
                record.args = tuple(
                    self._mask_pii(v) if isinstance(v, str) else v
                    for v in record.args
                )
        return True

    def _mask_pii(self, text: str) -> str:
        """对文本做 PII 脱敏。"""
        # 手机号
        text = PHONE_RE.sub(lambda m: m.group(1)[:3] + "****" + m.group(1)[-4:], text)
        # 邮箱：保留用户名前3字符 + ***@domain
        text = EMAIL_RE.sub(lambda m: m.group(1)[:3] + "***@" + m.group(2), text)
        # JSON 敏感键值对："answer": "xxx" → "answer": "***MASKED***"
        text = _SENSITIVE_KV_RE.sub(r'\1"***MASKED***"', text)
        # Cookie header
        text = _COOKIE_HEADER_RE.sub(r'\1***MASKED***', text)
        # Bearer token
        text = _BEARER_RE.sub(r'\1***MASKED***', text)
        return text


class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """滚动文件处理器：忽略 rollover 期的文件不存在错误（极端高频写入时可能触发）。"""

    def doRollover(self):
        try:
            super().doRollover()
        except FileNotFoundError:
            # 极端并发/高频下备份文件尚不存在，忽略本次滚动，下一轮自动恢复
            pass

    def emit(self, record):
        try:
            super().emit(record)
        except FileNotFoundError:
            # rollover 竞态导致的文件不存在，尝试一次 rollover 再重试
            try:
                self.doRollover()
                super().emit(record)
            except Exception:
                # 彻底失败则静默丢弃该条日志，不让日志把主进程打挂
                pass


def _default_log_path() -> Path:
    """默认日志路径：~/.local/state/fd-recruitment-bridge/bridge.log"""
    home = Path.home()
    return home / ".local" / "state" / "fd-recruitment-bridge" / "bridge.log"


def setup_logging(data_dir: str | None = None, level: int = logging.INFO) -> logging.Logger:
    """配置本地滚动日志。

    Args:
        data_dir: 可选数据目录（若提供，日志放在其 logs/ 子目录）；否则用默认路径
        level: 日志级别

    Returns:
        配置好的 logger 实例
    """
    if data_dir:
        log_path = Path(data_dir) / "logs" / "bridge.log"
    else:
        log_path = _default_log_path()

    log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("fd_recruitment_bridge")
    logger.setLevel(level)
    logger.propagate = False

    # 避免重复添加 handler（测试时可能多次调用）
    if logger.handlers:
        return logger

    # 滚动文件处理器：10MB × 3
    handler = SafeRotatingFileHandler(
        log_path,
        maxBytes=10 * 1024 * 1024,  # 10MB
        backupCount=3,
        encoding="utf-8",
    )
    handler.setLevel(level)

    # 格式：时间 级别 模块 消息
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    handler.setFormatter(fmt)
    handler.addFilter(PIIMaskingFilter())

    logger.addHandler(handler)

    # 同时输出到 stderr（级别 WARNING+），便于本地调试
    stderr_handler = logging.StreamHandler()
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(fmt)
    stderr_handler.addFilter(PIIMaskingFilter())
    logger.addHandler(stderr_handler)

    return logger


def get_logger() -> logging.Logger:
    """获取已配置的 logger；若未配置则按默认配置。"""
    logger = logging.getLogger("fd_recruitment_bridge")
    if not logger.handlers:
        return setup_logging()
    return logger


__all__ = ["setup_logging", "get_logger", "PIIMaskingFilter", "SafeRotatingFileHandler"]