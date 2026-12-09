import os

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(
        os.environ["LOS_DATABASE_URL"], row_factory=dict_row, connect_timeout=5,
    )


def database():
    with connect() as conn:
        yield conn
