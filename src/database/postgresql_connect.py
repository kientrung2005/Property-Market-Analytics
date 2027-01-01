import psycopg2

from configs.settings import Settings


class PostgresConnect:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.connection = None
        self.cursor = None

    def connect(self) -> None:
        if not self.settings.postgres_password:
            raise ValueError("Set POSTGRES_PASSWORD in .env before loading data.")
        self.connection = psycopg2.connect(
            host=self.settings.postgres_host,
            port=self.settings.postgres_port,
            user=self.settings.postgres_user,
            password=self.settings.postgres_password,
            dbname=self.settings.postgres_db,
            connect_timeout=10,
            application_name="property_market_elt",
            options="-c timezone=UTC",
        )
        try:
            self.cursor = self.connection.cursor()
        except Exception:
            self.connection.close()
            self.connection = None
            raise

    def close(self) -> None:
        try:
            if self.cursor is not None:
                self.cursor.close()
        finally:
            if self.connection is not None:
                self.connection.close()
            self.cursor = None
            self.connection = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        try:
            if exc_type is None:
                self.connection.commit()
            else:
                self.connection.rollback()
        finally:
            self.close()
