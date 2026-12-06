"""SQLAlchemy 2.x async integration, transactions, DTO mapping, and Alembic helpers."""

from shetabpy.database.alembic import (
    build_alembic_config,
    downgrade,
    render_alembic_env_template,
    upgrade_head,
)
from shetabpy.database.integration import SQLAlchemyDatabase, create_sqlalchemy_providers
from shetabpy.database.interfaces import DatabaseAdapter, DatabaseConfig
from shetabpy.database.transactions import (
    Transactional,
    map_model,
    map_models,
    transaction,
    wrap_service_transactional_methods,
)

__all__ = [
    "DatabaseAdapter",
    "DatabaseConfig",
    "SQLAlchemyDatabase",
    "Transactional",
    "build_alembic_config",
    "create_sqlalchemy_providers",
    "downgrade",
    "map_model",
    "map_models",
    "render_alembic_env_template",
    "transaction",
    "upgrade_head",
    "wrap_service_transactional_methods",
]
