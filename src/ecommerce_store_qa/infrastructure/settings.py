from typing import Literal, Self

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="QA_")
    api_key: SecretStr = SecretStr("")
    mongodb_uri: SecretStr = SecretStr("mongodb://localhost:27017")
    mongodb_database: str = "ecommerce_store_qa"
    ba_api_url: AnyHttpUrl | None = None
    ba_api_key: SecretStr = SecretStr("")
    e2e_github_token: SecretStr = SecretStr("")

    foundry_project_endpoint: str | None = Field(
        default=None, pattern=r"^https://[a-z0-9-]+\.services\.ai\.azure\.com/api/projects/[a-zA-Z0-9_-]+/?$"
    )
    foundry_agent_name: Literal["ecommerce-quality-assurance-hosted"] = "ecommerce-quality-assurance-hosted"
    planning_v2_agent_version: str | None = Field(default=None, pattern=r"^[1-9][0-9]*$")
    foundry_agent_version: str | None = Field(default=None, pattern=r"^[1-9][0-9]*$")

    @model_validator(mode="after")
    def check_foundry(self) -> Self:
        if (self.foundry_project_endpoint is None) != (self.foundry_agent_version is None):
            raise ValueError("Configure both the QA Foundry project and the tested agent version.")
        return self
