from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Reads configuration from environment variables or an optional .env file.
    All values can be overridden via docker-compose environment: blocks.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # PostgreSQL — asyncpg driver is required for SQLAlchemy async sessions.
    # Format: postgresql+asyncpg://user:password@host:port/dbname
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/aiplatform"

    # Redis — used as Celery broker and result backend.
    # Format: redis://host:port/db_index
    redis_url: str = "redis://localhost:6379/0"

    # Gemini API key for Google Gemini — used for test and patch generation.
    # The stable model id; the old "-preview" id is no longer listed by Google.
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.1-flash-lite"

    # GitHub credentials/repository, named after the orchestrator's variables
    # (GITHUB_TOKEN, GITHUB_REPOSITORY_URL) so both services share one .env.
    # GITHUB_PAT is still accepted as the older name for the token.
    github_pat: str = Field("", validation_alias=AliasChoices("GITHUB_TOKEN", "GITHUB_PAT"))
    github_repository_url: str = Field("", validation_alias="GITHUB_REPOSITORY_URL")

    # Same variable (and default) as the orchestrator. The orchestrator stops
    # accepting generated tests after this many rounds, so the final round is
    # when the AI engine must send its summary instead of another test.
    max_test_patching_attempts: int = Field(10, validation_alias="MAX_TEST_PATCHING_ATTEMPTS")

    # POST /generate-tests only writes fixtures into the source tree when this is on.
    allow_fixture_writes: bool = False

    # sentence-transformers model used to create vector embeddings.
    # all-MiniLM-L6-v2 produces 384-dimensional vectors.
    embedding_model: str = "all-MiniLM-L6-v2"
    embedding_dimensions: int = 384

    # Orchestrator callback — where to POST AIEngineResponse after processing a job.
    orchestrator_url: str = "http://localhost:8080"

    # Shared secret for HMAC-signing/verifying messages exchanged with the
    # orchestrator. Env var is INTERNAL_SECRET to match orchestrator/.env's
    # INTERNAL_SECRET exactly (both sides must use the same value).
    ai_engine_secret: str = Field(default="", validation_alias="INTERNAL_SECRET")


settings = Settings()
