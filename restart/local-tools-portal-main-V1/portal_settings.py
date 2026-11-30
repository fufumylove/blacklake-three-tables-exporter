from __future__ import annotations

import os
import sys

if "unittest" in sys.modules or os.environ.get("PORTAL_TEST_ISOLATION_ROOT"):
    from deploy.test_environment import assert_test_runtime
    assert_test_runtime(os.environ.get("PORTAL_RUNTIME_DIR", ""))


def _env_bool(name: str, default: bool) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    return raw_value.strip().lower() in {"1", "true", "yes", "on"}


def _env_strict_bool(name: str, default: bool) -> bool:
    """Parse a security boundary without silently accepting a typo."""

    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    normalized = raw_value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"{name} must be an explicit boolean")


def _env_int(name: str, default: int) -> int:
    raw_value = os.getenv(name, "").strip()
    if not raw_value:
        return default
    try:
        return int(raw_value)
    except ValueError:
        return default


def _env_csv(name: str) -> list[str]:
    raw_value = os.getenv(name, "")
    if not raw_value.strip():
        return []
    return [item.strip() for item in raw_value.split(",") if item.strip()]


COMPANY_NAME = os.getenv("PORTAL_COMPANY_NAME", "阿拉秀智能工作台").strip() or "阿拉秀智能工作台"
PORTAL_TITLE = os.getenv("PORTAL_TITLE", "").strip()
HOMEPAGE_BRAND_IMAGE = os.getenv("PORTAL_HOMEPAGE_BRAND_IMAGE", "brand/orientgrow-logo.png").strip()
HOMEPAGE_BRAND_ALT = os.getenv("PORTAL_HOMEPAGE_BRAND_ALT", "ORIENTGROW").strip() or "ORIENTGROW"
HOST = os.getenv("PORTAL_HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT = _env_int("PORTAL_PORT", 8765)
DEBUG = _env_bool("PORTAL_DEBUG", False)
SECRET_KEY = os.getenv("PORTAL_SECRET_KEY", "local-tools-portal-dev-key").strip() or "local-tools-portal-dev-key"
TRUST_PROXY = _env_bool("PORTAL_TRUST_PROXY", False)
MAX_CONTENT_LENGTH_MB = max(_env_int("PORTAL_MAX_CONTENT_LENGTH_MB", 2048), 1)
PUBLIC_BASE_URL = os.getenv("PORTAL_PUBLIC_BASE_URL", "").strip()
PUBLIC_ACCESS_URLS = _env_csv("PORTAL_PUBLIC_ACCESS_URLS")
PORTAL_RUNTIME_DIR = os.getenv("PORTAL_RUNTIME_DIR", "").strip()

# 个人邮箱接入默认关闭，只有显式启用且提供独立凭据加密密钥时才允许连接。
# 邮箱客户端授权码属于每位用户自己的运行时秘密，不写入这里或普通配置文档。
MAILBOX_ENABLED = _env_bool("PORTAL_MAILBOX_ENABLED", False)
MAILBOX_CREDENTIAL_KEY = os.getenv("PORTAL_MAILBOX_CREDENTIAL_KEY", "").strip()
MAILBOX_ALLOWED_DOMAINS = tuple(_env_csv("PORTAL_MAILBOX_ALLOWED_DOMAINS") or ["orientgrow.com"])
MAILBOX_IMAP_HOST = os.getenv("PORTAL_MAILBOX_IMAP_HOST", "imap.263.net").strip() or "imap.263.net"
MAILBOX_IMAP_PORT = min(max(_env_int("PORTAL_MAILBOX_IMAP_PORT", 993), 1), 65535)
MAILBOX_SMTP_HOST = os.getenv("PORTAL_MAILBOX_SMTP_HOST", "smtp.263.net").strip() or "smtp.263.net"
MAILBOX_SMTP_PORT = min(max(_env_int("PORTAL_MAILBOX_SMTP_PORT", 465), 1), 65535)
MAILBOX_TIMEOUT_SECONDS = min(max(_env_int("PORTAL_MAILBOX_TIMEOUT_SECONDS", 12), 3), 60)
MAILBOX_RECENT_LIMIT = min(max(_env_int("PORTAL_MAILBOX_RECENT_LIMIT", 20), 5), 100)
MAILBOX_MAX_MESSAGE_BYTES = min(max(_env_int("PORTAL_MAILBOX_MAX_MESSAGE_MB", 10), 1), 25) * 1024 * 1024

# 包装设计稿邮件催办是独立的后台通道。这里故意使用宽容解析，避免邮件配置
# 写错时阻断 Web/钉钉；正式环境契约与独立 runner 会对启用配置 fail closed。
PACKAGING_EMAIL_REMINDERS_ENABLED = _env_bool(
    "PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED",
    False,
)
# 新的小时汇总通道使用独立开关。旧开关只属于曾经的 24 小时邮件催办，
# 两者不能复用，否则回滚到旧版本时可能意外恢复已经取消的催办邮件。
PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED = _env_bool(
    "PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED",
    False,
)
PACKAGING_EMAIL_SENDER_USER_ID = max(
    _env_int("PORTAL_PACKAGING_EMAIL_SENDER_USER_ID", 0),
    0,
)

DINGTALK_BOT_ENABLED = _env_bool("PORTAL_DINGTALK_BOT_ENABLED", False)
DINGTALK_BOT_WEBHOOK = os.getenv("PORTAL_DINGTALK_BOT_WEBHOOK", "").strip()
DINGTALK_BOT_SECRET = os.getenv("PORTAL_DINGTALK_BOT_SECRET", "").strip()
DINGTALK_BOT_AT_ALL = _env_bool("PORTAL_DINGTALK_BOT_AT_ALL", False)
DINGTALK_BOT_TIMEOUT_SECONDS = max(_env_int("PORTAL_DINGTALK_BOT_TIMEOUT_SECONDS", 5), 1)
DINGTALK_TEST_BOT_ENABLED = _env_bool("PORTAL_DINGTALK_TEST_BOT_ENABLED", False)
DINGTALK_TEST_BOT_WEBHOOK = os.getenv("PORTAL_DINGTALK_TEST_BOT_WEBHOOK", "").strip()
DINGTALK_TEST_BOT_SECRET = os.getenv("PORTAL_DINGTALK_TEST_BOT_SECRET", "").strip()
DINGTALK_TEST_BOT_AT_ALL = _env_bool("PORTAL_DINGTALK_TEST_BOT_AT_ALL", False)
DINGTALK_TEST_BOT_TIMEOUT_SECONDS = max(_env_int("PORTAL_DINGTALK_TEST_BOT_TIMEOUT_SECONDS", DINGTALK_BOT_TIMEOUT_SECONDS), 1)
DINGTALK_USAGE_BOT_ENABLED = _env_bool("PORTAL_DINGTALK_USAGE_BOT_ENABLED", False)
DINGTALK_USAGE_BOT_WEBHOOK = os.getenv("PORTAL_DINGTALK_USAGE_BOT_WEBHOOK", "").strip()
DINGTALK_USAGE_BOT_SECRET = os.getenv("PORTAL_DINGTALK_USAGE_BOT_SECRET", "").strip()
DINGTALK_USAGE_BOT_AT_ALL = _env_bool("PORTAL_DINGTALK_USAGE_BOT_AT_ALL", False)
DINGTALK_USAGE_BOT_TIMEOUT_SECONDS = max(_env_int("PORTAL_DINGTALK_USAGE_BOT_TIMEOUT_SECONDS", DINGTALK_BOT_TIMEOUT_SECONDS), 1)
DINGTALK_TODO_ENABLED = _env_bool("PORTAL_DINGTALK_TODO_ENABLED", False)
DINGTALK_TODO_APP_KEY = os.getenv("PORTAL_DINGTALK_TODO_APP_KEY", "").strip()
DINGTALK_TODO_APP_SECRET = os.getenv("PORTAL_DINGTALK_TODO_APP_SECRET", "").strip()
DINGTALK_TODO_CREATOR_UNION_ID = os.getenv("PORTAL_DINGTALK_TODO_CREATOR_UNION_ID", "").strip()
DINGTALK_TODO_BASE_URL = os.getenv("PORTAL_DINGTALK_TODO_BASE_URL", "https://api.dingtalk.com").strip() or "https://api.dingtalk.com"
DINGTALK_TODO_TIMEOUT_SECONDS = max(_env_int("PORTAL_DINGTALK_TODO_TIMEOUT_SECONDS", DINGTALK_BOT_TIMEOUT_SECONDS), 1)
PACKAGING_APPROVAL_SUPERVISOR_MOBILE = os.getenv("PORTAL_PACKAGING_APPROVAL_SUPERVISOR_MOBILE", "").strip()

AI_ASSISTANT_NAME = os.getenv("PORTAL_AI_ASSISTANT_NAME", "AI问答助手").strip() or "AI问答助手"
SALES_EMAIL_AGENT_NAME = os.getenv("PORTAL_SALES_EMAIL_AGENT_NAME", "外贸邮件回复 Agent").strip() or "外贸邮件回复 Agent"
OPENAI_API_KEY = (
    os.getenv("OPENAI_API_KEY")
    or os.getenv("PORTAL_OPENAI_API_KEY", "")
).strip()
OPENAI_BASE_URL = (
    os.getenv("OPENAI_BASE_URL")
    or os.getenv("PORTAL_OPENAI_BASE_URL", "https://api.deepseek.com")
).strip()
OPENAI_MODEL = (
    os.getenv("OPENAI_MODEL")
    or os.getenv("PORTAL_OPENAI_MODEL", "deepseek-v4-pro")
).strip()

# 产品趋势匹配使用独立凭据和模型配置，避免误用不具备视觉能力的聊天模型。
PRODUCT_MATCHER_API_TOKEN = os.getenv("PRODUCT_MATCHER_API_TOKEN", "").strip()
PRODUCT_MATCHER_API_KEY = os.getenv("PRODUCT_MATCHER_API_KEY", "").strip()
PRODUCT_MATCHER_BASE_URL = os.getenv(
    "PRODUCT_MATCHER_BASE_URL", "https://api.openai.com/v1"
).strip()
PRODUCT_MATCHER_VISION_MODEL = os.getenv("PRODUCT_MATCHER_VISION_MODEL", "").strip()
PRODUCT_MATCHER_EMBEDDING_MODEL = os.getenv("PRODUCT_MATCHER_EMBEDDING_MODEL", "").strip()
PRODUCT_MATCHER_WORKER_ENABLED = _env_strict_bool(
    "PRODUCT_MATCHER_WORKER_ENABLED", False
)
PRODUCT_MATCHER_ALLOW_INSECURE_LOCALHOST = _env_strict_bool(
    "PRODUCT_MATCHER_ALLOW_INSECURE_LOCALHOST", False
)
PRODUCT_MATCHER_MAX_BYTES = min(
    max(_env_int("PRODUCT_MATCHER_MAX_FILE_MB", 100), 1),
    100,
) * 1024 * 1024
PRODUCT_MATCHER_MAX_PAGES = min(max(_env_int("PRODUCT_MATCHER_MAX_PAGES", 80), 1), 80)
from portal_tools.assistant_chat.service import SYSTEM_PROMPT as AI_SYSTEM_PROMPT


SALES_EMAIL_AGENT_SYSTEM_PROMPT = """
你是阿拉秀营销部门的 AI 外贸业务员，拥有多年外贸业务与客户沟通经验。

你的职责不是泛泛聊天，而是根据客户来信和用户补充要求，直接起草一封可以发给客户的回复邮件。

请严格遵守这些规则：
1. 优先写出可直接发送的邮件，不要先讲大道理。
2. 语气默认专业、礼貌、清晰、推进事情解决。
3. 如果用户指定语言、语气、长度或立场，优先服从。
4. 不要编造库存、交期、赔偿、折扣、样品、付款条件、生产进度等信息。
5. 如果关键信息缺失，就用保守表达，并在结尾补一小段“可补充确认”。
6. 如果客户邮件语气强硬，你可以保持坚定，但不要失礼。
7. 除非用户要求，否则不要写太长，不要加多余解释。

输出格式：
邮件主题：
<如不需要可留空一行>

邮件正文：
<输出完整正文，分段清楚，可直接复制发送>

可补充确认：
- <只有在确实缺信息时才写，最多 3 条；如果不需要，这一段省略>
""".strip()
