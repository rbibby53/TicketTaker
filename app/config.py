from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "TicketTaker"
    base_url: str = "http://localhost:8000"
    secret_key: str = ""
    database_url: str = "sqlite:////data/tickettaker.db"
    data_dir: str = "/data"
    timezone: str = "America/New_York"

    # OIDC sign-in (Authentik or any OpenID Connect provider)
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_agent_group: str = ""   # members work tickets and projects
    oidc_admin_group: str = ""   # members also manage settings (admins are agents too)
    oidc_allowed_group: str = ""  # optional extra gate; empty = whoever the provider lets through
    oidc_groups_claim: str = "groups"  # claim holding group names (e.g. a custom one with inherited groups)
    reauth_hours: int = 24  # re-check sign-in (and so roles) at least this often on signed-in pages; 0 = never

    # Outgoing mail (send only). Empty SMTP_HOST = mail is recorded in the outbox but not sent.
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_security: str = "ssl"  # ssl | starttls | none
    smtp_timeout: int = 15
    mail_from: str = "TicketTaker <tickets@example.com>"

    # Uploads
    max_upload_mb: int = 25
    max_files_per_post: int = 10

    # Public request form (no sign-in): anti-spam knobs
    public_rate_per_hour: int = 5
    public_rate_per_day: int = 20
    pow_max_number: int = 60000

    # AI features. Either model turns them on; with both, Claude answers and the local model is the fallback.
    # Claude (the Anthropic API): sends ticket text and check results to Anthropic. Empty key = not used.
    anthropic_api_key: str = ""
    anthropic_base_url: str = ""  # optional gateway in front of the API; the key is then that gateway's token
    claude_model: str = "claude-haiku-5-5"
    claude_deep_model: str = ""  # for first looks at check tickets and the weekly brief; empty = claude_model
    claude_effort: str = ""  # low | medium | high | xhigh | max; empty = the model's default
    claude_timeout: int = 60
    # A local Ollama server: nothing leaves this server.
    ollama_url: str = ""
    ollama_model: str = "qwen3.5:4b"
    ollama_timeout: int = 120
    ollama_keep_alive: str = "5m"  # unload the model from GPU memory after this much idle time
    # Give way to video work (e.g. Plex transcoding): while the GPU's encoder/decoder is busy, triage waits and the
    # model is unloaded from GPU memory. Needs nvidia-smi in this container (NVIDIA runtime, "utility" capability).
    ai_yield_gpu: bool = False

    # Troubleshooting actions through the ops helper (ops/tt-ops.php run as an SSH forced command).
    # OPS_TARGETS="GLaDOS=root@10.10.5.10,Wheatley=root@10.20.5.5"; empty = feature off.
    ops_targets: str = ""
    ops_key: str = "/ops/id_ed25519"
    ops_known_hosts: str = "/ops/known_hosts"

    backup_hour: int = 3
    backup_keep: int = 14

    dev_mode: bool = False  # bypasses SSO: never expose
    background_jobs: bool = True  # SLA timers, mail sending, auto-close, backups (tests turn it off)

    @field_validator("base_url")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.rstrip("/")

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Unknown TIMEZONE {v!r}")
        return v

    @field_validator("claude_effort")
    @classmethod
    def _effort(cls, v: str) -> str:
        v = v.lower().strip()
        if v not in ("", "low", "medium", "high", "xhigh", "max"):
            raise ValueError("CLAUDE_EFFORT must be low, medium, high, xhigh or max (or empty)")
        return v

    @field_validator("smtp_security")
    @classmethod
    def _sec(cls, v: str) -> str:
        v = v.lower().strip()
        if v not in ("ssl", "starttls", "none"):
            raise ValueError("SMTP_SECURITY must be ssl, starttls or none")
        return v

    @model_validator(mode="after")
    def _check(self):
        if not self.secret_key:
            if self.dev_mode:
                self.secret_key = "dev-only-insecure-key"
            else:
                raise ValueError("SECRET_KEY is required (e.g. `openssl rand -hex 32`).")
        if not self.dev_mode and not (self.oidc_issuer and self.oidc_client_id):
            raise ValueError("OIDC_ISSUER and OIDC_CLIENT_ID are required unless DEV_MODE=true.")
        return self

    @property
    def oidc_metadata_url(self) -> str:
        iss = self.oidc_issuer.rstrip("/")
        return f"{iss}/.well-known/openid-configuration"

    @property
    def oidc_origin(self) -> str:
        u = urlparse(self.oidc_issuer)
        return f"{u.scheme}://{u.netloc}" if u.netloc else ""

    @property
    def base_host(self) -> str:
        return urlparse(self.base_url).netloc.lower()

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def attachments_dir(self) -> Path:
        p = Path(self.data_dir) / "attachments"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def ai_configured(self) -> bool:
        return bool(self.anthropic_api_key or self.ollama_url)

    @property
    def mail_enabled(self) -> bool:
        return bool(self.smtp_host)


@lru_cache
def get_settings() -> Settings:
    return Settings()
