from hashlib import sha256
from re import findall
from typing import Protocol
from uuid import UUID, uuid5

from pydantic import Field, ValidationError, model_validator

from ecommerce_store_qa.application.e2e_models import E2E_REPOSITORY, E2EModel, E2EUnavailableError
from ecommerce_store_qa.application.session_service import (
    CaptureExchange,
    ExchangeConflictError,
    ExchangeNotFoundError,
    SessionService,
    canonical_json,
)
from ecommerce_store_qa.domain.session import ExchangeSource, Operation

CONTEXT_PATHS = (
    "template.md",
    "templates/api-scenario.feature",
    "features/users/customer-profiles.feature",
    "steps/api.steps.js",
    "support/api-checks.js",
    "support/api-projects.js",
    "playwright.config.js",
)
_REQUEST = canonical_json({"kind": "functional-api-context", "repository": E2E_REPOSITORY, "ref": "main"})


class AuthorSessionRequiredError(Exception):
    pass


class ContextFile(E2EModel):
    path: str
    content: str
    sha256: str


class AuthoringContext(E2EModel):
    repository: str = E2E_REPOSITORY
    commit_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    template_version: str
    template_sha256: str
    files: tuple[ContextFile, ...]

    @model_validator(mode="after")
    def verify(self) -> AuthoringContext:
        if self.repository != E2E_REPOSITORY or tuple(f.path for f in self.files) != CONTEXT_PATHS:
            raise ValueError("Unexpected authoring sources")
        for file in self.files:
            if (
                not file.content.strip()
                or "\x00" in file.content
                or sha256(file.content.encode()).hexdigest() != file.sha256
            ):
                raise ValueError("Invalid source content")
        if self.template_sha256 != self.files[0].sha256 or self.template_version != version(self.files[0].content):
            raise ValueError("Template metadata mismatch")
        return self


def version(template: str) -> str:
    matches = findall(r"(?m)^Version: ([0-9]+\.[0-9]+\.[0-9]+)\r?$", template)
    if len(matches) != 1:
        raise ValueError("Expected one template version")
    return matches[0]


class ContextReader(Protocol):
    async def read_context(self) -> AuthoringContext: ...


class ContextService:
    def __init__(self, sessions: SessionService, reader: ContextReader | None) -> None:
        self._sessions = sessions
        self._reader = reader

    async def pin(self, session_id: UUID) -> AuthoringContext:
        if (await self._sessions.get(session_id)).operation != Operation.AUTHOR:
            raise AuthorSessionRequiredError
        exchange_id = uuid5(session_id, "functional-api-context")
        try:
            exchange = await self._sessions.get_exchange(session_id, exchange_id)
        except ExchangeNotFoundError:
            if self._reader is None:
                raise E2EUnavailableError from None
            context = await self._reader.read_context()
            capture = CaptureExchange(ExchangeSource.E2E, _REQUEST, context.model_dump_json(by_alias=True), None)
            try:
                exchange = await self._sessions.capture(session_id, exchange_id, capture)
            except ExchangeConflictError:
                # A concurrent request may have pinned a different main revision first.
                exchange = await self._sessions.get_exchange(session_id, exchange_id)
        if exchange.source != ExchangeSource.E2E or exchange.request_json != _REQUEST:
            raise ExchangeConflictError
        try:
            return AuthoringContext.model_validate_json(exchange.response_json)
        except ValidationError:
            raise ExchangeConflictError from None
