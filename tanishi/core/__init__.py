"""
Tanishi Configuration — All settings in one place.
Stability patch: bulletproof path handling, never crashes on missing .env.
"""

import os
from pathlib import Path
from typing import Optional
from pydantic_settings import BaseSettings
from pydantic import AliasChoices, Field, field_validator

from tanishi import __version__ as _TANISHI_VERSION
from tanishi.config.models import CLAUDE_DEFAULT, OLLAMA_DEFAULT

# Load `.env` from the repo root first (so `python -m tanishi.api.server` works even if cwd ≠ project).
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_REPO_ENV = _PROJECT_ROOT / ".env"
_ENV_FILES = tuple(
    p
    for p in (_REPO_ENV, Path(".env"))
    if p.is_file()
)


def default_tanishi_home() -> Path:
    """$TANISHI_HOME, else ~/.tanishi, read when called (D23).

    Never evaluate this at import: the suite imports tanishi.core at collection, before its fixture moves HOME, so an
    import-time default would point every later config at the real home.
    """
    return Path(os.environ.get("TANISHI_HOME") or Path.home() / ".tanishi").expanduser()


class TanishiConfig(BaseSettings):
    """Central configuration for Project Tanishi."""

    # --- Identity ---
    name: str = "Tanishi"
    version: str = _TANISHI_VERSION

    # --- LLM Providers ---
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    claude_model: str = Field(default=CLAUDE_DEFAULT, alias="CLAUDE_MODEL")
    ollama_base_url: str = Field(default="http://localhost:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default=OLLAMA_DEFAULT, alias="OLLAMA_MODEL")
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")

    # --- Paths (accept both DB_PATH and TANISHI_DB_PATH) ---
    tanishi_home: Path = Field(default_factory=default_tanishi_home)  # resolved per build, never at import (D23)
    db_path: Optional[Path] = Field(default=None, alias="DB_PATH")
    memory_path: Optional[Path] = Field(default=None)
    skills_path: Optional[Path] = Field(default=None)
    logs_path: Optional[Path] = Field(default=None)

    # --- Security ---
    master_password: str = Field(default="", alias="TANISHI_MASTER_PASSWORD")
    encryption_key: str = Field(default="", alias="TANISHI_ENCRYPTION_KEY")

    # --- Server ---
    host: str = Field(default="127.0.0.1", alias="TANISHI_HOST")
    port: int = Field(default=8888, alias="TANISHI_PORT")
    api_token: str = Field(default="", alias="TANISHI_API_TOKEN", repr=False)

    # --- Behavior ---
    default_llm: str = Field(
        default="claude",
        validation_alias=AliasChoices("DEFAULT_LLM", "default_llm"),
    )
    privacy_mode: bool = False
    offline_mode: bool = Field(default=False, alias="TANISHI_OFFLINE")
    max_conversation_history: int = 50
    auto_improve: bool = True

    model_config = {
        "env_file": _ENV_FILES if _ENV_FILES else ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    @field_validator("tanishi_home", mode="before")
    @classmethod
    def _home_not_empty(cls, value):
        """An empty TANISHI_HOME (env or .env) means "unset", not the working directory."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return default_tanishi_home()
        return value

    def model_post_init(self, __context):
        """Set up derived paths and ensure directories exist."""
        # "~" in TANISHI_HOME means the home at build time, not a folder named "~" in the working directory.
        self.tanishi_home = Path(self.tanishi_home).expanduser()
        # Also check TANISHI_DB_PATH as fallback
        if self.db_path is None:
            tanishi_db = os.getenv("TANISHI_DB_PATH", "")
            if tanishi_db:
                self.db_path = Path(tanishi_db).expanduser()
            else:
                self.db_path = self.tanishi_home / "tanishi.db"

        # Expand user paths (handle ~ on all platforms)
        self.db_path = Path(self.db_path).expanduser().resolve() if self.db_path else self.tanishi_home / "tanishi.db"

        if self.memory_path is None:
            self.memory_path = self.tanishi_home / "memory"
        if self.skills_path is None:
            self.skills_path = self.tanishi_home / "skills"
        if self.logs_path is None:
            self.logs_path = self.tanishi_home / "logs"

        # Create directories (never crash on this)
        try:
            for path in [self.tanishi_home, self.memory_path, self.skills_path, self.logs_path]:
                path.mkdir(parents=True, exist_ok=True)
            # Ensure db directory exists
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass


# Singleton
_config = None


def get_config() -> TanishiConfig:
    """Get or create the global config instance."""
    global _config
    if _config is None:
        try:
            _config = TanishiConfig()
        except Exception as e:
            # Nuclear fallback — use all defaults, never crash
            print(f"  Warning: Config error ({e}). Using defaults.")
            _config = TanishiConfig(
                _env_file=None,  # Skip .env file
            )
    return _config
