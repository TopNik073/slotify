# ruff: noqa: INP001
"""Alembic environment; credentials are URL-encoded and ConfigParser-safe."""

import os

from datetime import UTC
from datetime import datetime
from logging.config import fileConfig

from alembic.script import ScriptDirectory
from dotenv import load_dotenv
from sqlalchemy import engine_from_config
from sqlalchemy import pool
from sqlalchemy.engine import URL

from alembic import context
from src.database.models import BaseORM

load_dotenv()
config = context.config
required = ('DB_USER', 'DB_PASS', 'DB_HOST', 'DB_PORT', 'DB_NAME')
missing = [name for name in required if os.getenv(name) is None]
if missing:
    raise RuntimeError(f'Missing database environment variables: {", ".join(missing)}')
url = URL.create(
    'postgresql+psycopg2',
    username=os.environ['DB_USER'],
    password=os.environ['DB_PASS'],
    host=os.environ['DB_HOST'],
    port=int(os.environ['DB_PORT']),
    database=os.environ['DB_NAME'],
)
config.set_main_option('sqlalchemy.url', url.render_as_string(hide_password=False).replace('%', '%%'))
if config.config_file_name is not None:
    fileConfig(config.config_file_name)
target_metadata = BaseORM.metadata


def process_revision_directives(migration_context, revision, directives):
    if not directives:
        return
    head = ScriptDirectory.from_config(migration_context.config).get_current_head()
    number = int(head[:4]) + 1 if head else 0
    directives[0].rev_id = f'{number:04d}_{datetime.now(UTC):%Y_%m_%d_%H_%M}'


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option('sqlalchemy.url'),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={'paramstyle': 'named'},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}), prefix='sqlalchemy.', poolclass=pool.NullPool
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            process_revision_directives=process_revision_directives,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
