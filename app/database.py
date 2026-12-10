from sqlalchemy import create_engine, text, inspect
from sqlalchemy.orm import sessionmaker, declarative_base
import logging
from app.config import settings

logger = logging.getLogger("NextGenYield:DB")

# Configure engine with connect_args for SQLite if used
connect_args = {}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def run_idempotent_schema_migrations(target_engine=engine) -> None:
    """
    Safely apply additive nullable column migrations on existing PostgreSQL or SQLite tables
    because Base.metadata.create_all() does not ALTER already-created tables.
    """
    dialect = target_engine.dialect.name
    inspector = inspect(target_engine)
    existing_tables = set(inspector.get_table_names())

    additive_columns = [
        ("users", "is_profile_public", "BOOLEAN NOT NULL DEFAULT TRUE"),
        ("fields", "soil_texture", "VARCHAR(25) DEFAULT 'Clay Loam'"),
        ("fields", "soil_fertility", "VARCHAR(15) DEFAULT 'medium'"),
        ("fields", "is_saline", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("fields", "water_source", "VARCHAR(30) DEFAULT 'canal'"),
        ("fields", "warabandi_weekday", "INTEGER"),
        ("crop_cycles", "fertilizer_type", "VARCHAR(30) DEFAULT 'dap_urea'"),
        ("irrigation_schedules", "completed_at", "TIMESTAMP"),
        ("farm_employees", "invitation_message", "TEXT"),
        ("farm_employees", "invited_at", "TIMESTAMP"),
        ("farm_employees", "responded_at", "TIMESTAMP"),
    ]

    with target_engine.begin() as conn:
        for table_name, col_name, col_ddl in additive_columns:
            if table_name not in existing_tables:
                continue
            existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
            if col_name in existing_cols:
                continue
            if dialect == "postgresql":
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {col_name} {col_ddl}"))
            else:
                # SQLite does not support ADD COLUMN IF NOT EXISTS; we checked existing_cols above
                sqlite_ddl = (
                    col_ddl
                    .replace("BOOLEAN NOT NULL DEFAULT FALSE", "BOOLEAN DEFAULT 0")
                    .replace("BOOLEAN NOT NULL DEFAULT TRUE", "BOOLEAN DEFAULT 1")
                )
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {sqlite_ddl}"))
            logger.info(f"Migrated schema: added {table_name}.{col_name}")

        # Widen schedule text columns safely on PostgreSQL so detailed doses never truncate
        if dialect == "postgresql":
            widening = [
                ("fertilizer_schedules", "nutrient_type", "VARCHAR(80)"),
                ("fertilizer_schedules", "dose_per_acre", "VARCHAR(120)"),
                ("irrigation_schedules", "event_name", "VARCHAR(80)"),
                ("irrigation_schedules", "water_source", "VARCHAR(40)"),
            ]
            for table_name, col_name, col_type in widening:
                if table_name in existing_tables:
                    try:
                        conn.execute(text(f"ALTER TABLE {table_name} ALTER COLUMN {col_name} TYPE {col_type}"))
                    except Exception as exc:
                        logger.debug(f"Skip widen {table_name}.{col_name}: {exc}")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

