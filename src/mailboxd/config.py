"""YAML config loader.

Single file, validated via pydantic. Each mailbox can have any subset of
{imap, smtp} — at least one is required. `name` must be unique and
URL-safe (it becomes a path segment in the HTTP API).

String values may reference environment variables as `${NAME}` so secrets
(passwords, tokens) can stay out of the file.
"""

from __future__ import annotations

import logging
import os
import re
from decimal import Decimal, localcontext
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

DEFAULT_CONFIG_PATH = "/etc/mailboxd/config.yaml"
DEFAULT_STATE_PATH = "/var/lib/mailboxd/state.db"
_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_IDENTITY_PATTERN_RE = re.compile(
    r"\*@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)

log = logging.getLogger(__name__)

TlsMode = Literal["ssl", "starttls", "none"]
Scope = Literal["read", "draft", "organize", "send", "delete", "admin"]
ALL_SCOPES: tuple[str, ...] = ("read", "draft", "organize", "send", "delete", "admin")
_DURATION_COMPONENT = r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)"
_DURATION_RE = re.compile(rf"(?:{_DURATION_COMPONENT})+")
_DURATION_COMPONENT_RE = re.compile(_DURATION_COMPONENT)
_DURATION_MAX_LENGTH = 64
_DURATION_SECONDS = {
    "ms": Decimal("0.001"),
    "s": Decimal(1),
    "m": Decimal(60),
    "h": Decimal(3600),
}
_IMAP_TIMEOUT_MIN_SECONDS = _DURATION_SECONDS["ms"]
_IMAP_TIMEOUT_MAX_SECONDS = _DURATION_SECONDS["h"]


def _imap_timeout_seconds(value: str) -> float:
    if not _DURATION_RE.fullmatch(value):
        raise ValueError("timeout requires a duration such as 30s or 1m30s, using ms, s, m or h")
    with localcontext() as context:
        # Preserve small excesses at the bounds even when components have many digits.
        context.prec = _DURATION_MAX_LENGTH * 2
        seconds = sum(
            (
                Decimal(number) * _DURATION_SECONDS[unit]
                for number, unit in _DURATION_COMPONENT_RE.findall(value)
            ),
            Decimal(0),
        )
    if not _IMAP_TIMEOUT_MIN_SECONDS <= seconds <= _IMAP_TIMEOUT_MAX_SECONDS:
        raise ValueError("timeout must be between 1ms and 1h inclusive")
    return float(seconds)


class ImapConfig(BaseModel):
    host: str
    port: int = Field(default=993, ge=1, le=65535)
    tls: TlsMode = "ssl"
    username: str
    password: str
    default_folder: str = "INBOX"
    timeout: str = Field(default="30s", strict=True, max_length=_DURATION_MAX_LENGTH)

    @field_validator("timeout")
    @classmethod
    def _valid_timeout(cls, value: str) -> str:
        _imap_timeout_seconds(value)
        return value

    @property
    def timeout_seconds(self) -> float:
        return _imap_timeout_seconds(self.timeout)


class Identity(BaseModel):
    """An exact sender or an opt-in `*@domain` identity template."""

    address: str
    name: str = ""
    default: bool = False
    signature_text: str | None = None
    signature_html: str | None = None

    @field_validator("address")
    @classmethod
    def _check_address(cls, v: str) -> str:
        v = v.strip()
        if (
            "@" not in v
            or any(c in v for c in "<> ,")
            or any(ord(c) < 32 or ord(c) == 127 for c in v)
        ):
            raise ValueError(f"identity address {v!r} must be a bare email address")
        if "*" in v and not _IDENTITY_PATTERN_RE.fullmatch(v):
            raise ValueError("identity patterns must have the form *@domain with an exact domain")
        return v

    @property
    def is_pattern(self) -> bool:
        return self.address.startswith("*@")

    def matches(self, address: str) -> bool:
        """Match an exact address or a valid concrete address in this pattern's domain."""
        if not self.is_pattern:
            return self.address.lower() == address.lower()
        if "*" in address or any(ord(c) < 32 or ord(c) == 127 for c in address):
            return False
        try:
            parsed = Address(addr_spec=address)
        except (ValueError, HeaderParseError):
            return False
        return bool(parsed.username) and parsed.domain.lower() == self.address[2:].lower()

    def formatted(self) -> str:
        # Unencoded (e.g. "L'équipe CGS" <contact@x>); the SMTP policy encodes it on the wire.
        if not self.name:
            return self.address
        return str(Address(display_name=self.name, addr_spec=self.address))


class SmtpConfig(BaseModel):
    host: str
    port: int = Field(default=587, ge=1, le=65535)
    tls: TlsMode = "starttls"
    username: str
    password: str
    from_address: str
    identities: list[Identity] = Field(default_factory=list)
    # Most servers do not file outgoing mail themselves; Gmail does (set false there).
    save_sent: bool = True
    # Per-mailbox override of send_guard.per_hour.
    per_hour: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _concrete_default(self) -> "SmtpConfig":
        identities = self.all_identities()
        if any(i.is_pattern and i.default for i in identities):
            raise ValueError("a wildcard identity cannot be the default sender")
        if all(i.is_pattern for i in identities):
            raise ValueError("smtp.identities requires at least one concrete sender")
        return self

    def all_identities(self) -> list[Identity]:
        """Configured identities, or one derived from `from_address`."""
        if self.identities:
            return list(self.identities)
        name, addr = parseaddr(self.from_address)
        return [Identity(address=addr or self.from_address, name=name, default=True)]

    def default_identity(self) -> Identity:
        ids = self.all_identities()
        for i in ids:
            if i.default:
                return i
        return next(i for i in ids if not i.is_pattern)


class FoldersConfig(BaseModel):
    """Special folders. `None` means auto-detect (SPECIAL-USE, then usual names)."""

    sent: str | None = None
    drafts: str | None = None
    trash: str | None = None
    junk: str | None = None


class MailboxConfig(BaseModel):
    name: str
    description: str = ""
    imap: ImapConfig | None = None
    smtp: SmtpConfig | None = None
    folders: FoldersConfig = Field(default_factory=FoldersConfig)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError(f"mailbox name {v!r} invalid: must match [a-zA-Z0-9_-]+")
        return v

    @model_validator(mode="after")
    def _has_at_least_one_protocol(self) -> "MailboxConfig":
        if self.imap is None and self.smtp is None:
            raise ValueError(
                f"mailbox {self.name!r} declares no protocols — " "set at least one of imap / smtp"
            )
        return self

    def own_addresses(self) -> set[str]:
        out: set[str] = set()
        if self.imap is not None and "@" in self.imap.username:
            out.add(self.imap.username.lower())
        if self.smtp is not None:
            out.update(i.address.lower() for i in self.smtp.all_identities())
        return out


class TokenConfig(BaseModel):
    """A bearer token and what it may do."""

    name: str
    token: str
    scopes: list[Scope] = Field(default_factory=lambda: list(ALL_SCOPES))  # type: ignore[arg-type]
    mailboxes: list[str] | Literal["*"] = "*"
    # Force dry-run sends for this token (a request can enable dry-run, never disable it).
    dry_run: bool = False

    @field_validator("token")
    @classmethod
    def _no_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("auth.tokens must not contain empty strings")
        return v


class AuthConfig(BaseModel):
    """Bearer-token auth. Empty token lists deny access to protected endpoints.

    Entries are either a bare string (legacy: every scope on every mailbox)
    or a `TokenConfig` mapping with a name, scopes and a mailbox allow-list.
    """

    tokens: list[str | TokenConfig] = Field(default_factory=list)
    # Only Authentication-Results headers stamped by this authserv-id are trusted.
    trusted_authserv_id: str | None = None

    @field_validator("tokens")
    @classmethod
    def _no_empty_tokens(cls, v: list[str | TokenConfig]) -> list[str | TokenConfig]:
        for t in v:
            if isinstance(t, str) and (not t or not t.strip()):
                raise ValueError("auth.tokens must not contain empty strings")
        return v

    def token_configs(self) -> list[TokenConfig]:
        out: list[TokenConfig] = []
        for i, t in enumerate(self.tokens):
            if isinstance(t, TokenConfig):
                out.append(t)
            else:
                out.append(TokenConfig(name=f"legacy-{i}", token=t))
        return out


class SendGuardConfig(BaseModel):
    dry_run: bool = False
    # Max sends per rolling hour, per mailbox and per token. 0 disables the limit.
    per_hour: int = Field(default=60, ge=0)


class LimitsConfig(BaseModel):
    # Largest raw message read from IMAP; bigger ones are refused before download.
    incoming_message_max_bytes: int = Field(default=32 * 1024 * 1024, ge=1024)
    request_max_bytes: int = Field(default=32 * 1024 * 1024, ge=128, le=128 * 1024 * 1024)
    attachment_max_bytes: int = Field(default=15 * 1024 * 1024, ge=1)
    # Total size of attachments added to an outgoing message.
    outgoing_attachments_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1)
    # Raw source and base64 attachments returned inline through MCP are capped.
    mcp_inline_max_bytes: int = Field(default=512 * 1024, ge=1024)


McpResultContent = Literal["both", "text", "structured"]


class McpConfig(BaseModel):
    # Where a successful tool result goes: both the text block and
    # structuredContent (the MCP spec's recommendation), or only one of them.
    # Error results always keep their text block.
    result_content: McpResultContent = "both"


class StateConfig(BaseModel):
    path: str = Field(
        default_factory=lambda: os.environ.get("MAILBOXD_STATE_PATH", DEFAULT_STATE_PATH)
    )


class WebhookConfig(BaseModel):
    url: str
    secret: str
    mailboxes: list[str] | Literal["*"] = "*"

    @field_validator("url")
    @classmethod
    def _valid_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or any(ord(c) < 33 for c in value)
        ):
            raise ValueError("webhook URL requires http(s), a hostname and no userinfo or fragment")
        parsed.port
        return value

    @field_validator("secret")
    @classmethod
    def _valid_secret(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("webhook secret must not be empty")
        return value


class WatchConfig(BaseModel):
    webhooks: list[WebhookConfig] = Field(default_factory=list)
    folder: str = "INBOX"
    # Fallback poll interval when the server lacks IDLE.
    poll_seconds: int = Field(default=60, ge=5)


def _default_labels() -> dict[str, str]:
    return {"suspect": "$Suspect", "a_traiter": "$ATraiter", "fait": "$Fait"}


class Config(BaseModel):
    log_level: str = "INFO"
    auth: AuthConfig = Field(default_factory=AuthConfig)
    mailboxes: list[MailboxConfig] = Field(default_factory=list)
    state: StateConfig = Field(default_factory=StateConfig)
    send_guard: SendGuardConfig = Field(default_factory=SendGuardConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    # Friendly label -> IMAP keyword.
    labels: dict[str, str] = Field(default_factory=_default_labels)
    watch: WatchConfig = Field(default_factory=WatchConfig)

    @model_validator(mode="after")
    def _unique_names(self) -> "Config":
        seen: set[str] = set()
        for m in self.mailboxes:
            if m.name in seen:
                raise ValueError(f"duplicate mailbox name: {m.name!r}")
            seen.add(m.name)
        token_names: set[str] = set()
        token_values: set[str] = set()
        for t in self.auth.token_configs():
            if t.name in token_names:
                raise ValueError(f"duplicate token name: {t.name!r}")
            token_names.add(t.name)
            if not t.name.strip() or t.token in token_values:
                raise ValueError("token names must be nonempty and bearer values must be unique")
            token_values.add(t.token)
            if t.mailboxes != "*":
                unknown = [n for n in t.mailboxes if n not in seen]
                if unknown:
                    raise ValueError(f"token {t.name!r} references unknown mailboxes: {unknown}")
        for hook in self.watch.webhooks:
            if hook.mailboxes != "*" and set(hook.mailboxes) - seen:
                raise ValueError("webhook references unknown mailboxes")
        for label, kw in self.labels.items():
            if not kw or any(c in kw for c in ' ()"\\%*{]\r\n') or kw.startswith("\\"):
                raise ValueError(f"label {label!r} maps to invalid IMAP keyword {kw!r}")
        return self

    def get(self, name: str) -> MailboxConfig | None:
        for m in self.mailboxes:
            if m.name == name:
                return m
        return None


class ConfigError(Exception):
    """Raised when config can't be loaded or is invalid."""


def _interpolate(value: Any, where: str = "") -> Any:
    if isinstance(value, str):

        def repl(m: re.Match[str]) -> str:
            var = m.group(1)
            if var not in os.environ:
                raise ConfigError(f"environment variable {var!r} referenced at {where} is unset")
            return os.environ[var]

        return _ENV_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _interpolate(v, f"{where}.{k}" if where else str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate(v, f"{where}[{i}]") for i, v in enumerate(value)]
    return value


def _describe(err: ValidationError) -> str:
    """Field paths and rule messages only: input values may hold passwords or tokens."""
    parts = []
    for e in err.errors(include_input=False, include_url=False):
        where = ".".join(str(x) for x in e["loc"]) or "config"
        parts.append(f"{where}: {e['msg']}")
    return "; ".join(parts)


def load_config(path: str | None = None) -> Config:
    cfg_path = path or os.environ.get("MAILBOXD_CONFIG") or DEFAULT_CONFIG_PATH
    p = Path(cfg_path)
    if not p.is_file():
        raise ConfigError(f"config not found: {cfg_path}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"config {cfg_path} is not valid YAML") from e
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"config {cfg_path} must be a YAML mapping")
    raw = _interpolate(raw)
    try:
        cfg = Config.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(f"config {cfg_path} invalid: {_describe(e)}") from e
    except ValueError as e:
        raise ConfigError(f"config {cfg_path} invalid; check field types and references") from e
    legacy = [t for t in cfg.auth.tokens if isinstance(t, str)]
    if legacy:
        log.warning(
            "%d bare auth token(s) grant every scope on every mailbox; "
            "prefer {name, token, scopes, mailboxes} entries",
            len(legacy),
        )
    return cfg
