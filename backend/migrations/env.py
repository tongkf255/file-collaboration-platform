from alembic import context
from file_platform.config import DatabaseSettings
from file_platform.database import Base, create_database
from file_platform import models, maintenance  # register model metadata

def include_object(obj, name, type_, reflected, compare_to):
    # Pre-existing operational test tables are not owned by this application.
    # Destructive table removal must be written and reviewed explicitly.
    return not (type_ == "table" and reflected and compare_to is None)


# Only migration commands may change schema; API startup never calls create_all.
settings = DatabaseSettings.from_env()
if context.is_offline_mode():
    context.configure(url=settings.url(), target_metadata=Base.metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()
else:
    def run(connection):
        context.configure(connection=connection, target_metadata=Base.metadata,
                          compare_type=True, include_object=include_object)
        with context.begin_transaction():
            context.run_migrations()

    supplied = context.config.attributes.get("connection")
    if supplied is not None:
        run(supplied)
    else:
        engine = create_database(settings)
        try:
            with engine.connect() as connection:
                run(connection)
        finally:
            engine.dispose()
