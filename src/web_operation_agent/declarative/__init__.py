"""Declarative application onboarding SDK for first-party PageHelm integrations."""
from .declarative import (
    DeclarativeAppSpec,
    DeclarativeApplicationAdapter,
    DeclarativeIdentityPort,
    HttpWhoamiIdentityPort,
    IdentityResolver,
    ResolvedActor,
)
from .declarative_client import CollectionReadResult, PaginationSpec
from .declarative_host import DeclarativeHostConfig, DeclarativeSessionHost
from .declarative_loop import (
    DeclarativeGoalPort,
    DeclarativeModelGoalPort,
    DeclarativeProcedure,
    build_declarative_profile,
)
from .declarative_writes import StatusToggleSpec, SubmitSpec, TypedWriteSpec, admit_armed_write
from .openapi import (
    EntitySpec,
    FRONTEND_PRESETS,
    FieldSpec,
    FormSpec,
    FrontendPreset,
    PageSpec,
    QueryFormSpec,
    entities_from_openapi,
)

__all__ = [
    "CollectionReadResult",
    "DeclarativeAppSpec",
    "DeclarativeApplicationAdapter",
    "DeclarativeGoalPort",
    "DeclarativeHostConfig",
    "DeclarativeIdentityPort",
    "DeclarativeModelGoalPort",
    "DeclarativeProcedure",
    "DeclarativeSessionHost",
    "EntitySpec",
    "FRONTEND_PRESETS",
    "FieldSpec",
    "FormSpec",
    "FrontendPreset",
    "HttpWhoamiIdentityPort",
    "IdentityResolver",
    "PageSpec",
    "PaginationSpec",
    "QueryFormSpec",
    "ResolvedActor",
    "StatusToggleSpec",
    "SubmitSpec",
    "TypedWriteSpec",
    "admit_armed_write",
    "build_declarative_profile",
    "entities_from_openapi",
]
