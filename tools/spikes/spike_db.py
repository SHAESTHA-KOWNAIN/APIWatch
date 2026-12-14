"""Reconstructed spike harness. Only the UUID database receives specification SQL."""

import hashlib
import re
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
from dotenv import dotenv_values
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
schema = (ROOT / "docs/4_database_schema.md").read_text(encoding="utf8")
blocks = re.findall(r"```sql\n(.*?)\n```", schema, re.DOTALL)
DDL = next(block for block in blocks if block.startswith("CREATE TABLE users"))
QUERIES = {
    block.splitlines()[0].split(":")[1].split()[0]: block.split("\n", 1)[1]
    for block in blocks
    if block.startswith("-- Q:")
}


def query(db, name, *args):
    # Translate positional markers to psycopg binding syntax, preserving repeated arguments.
    params = []

    def bind(match):
        params.append(args[int(match[1]) - 1])
        return "%s"

    body = re.sub(r"(?m)^\s*--.*$", "", QUERIES[name])
    statement = re.sub(r"\$(\d+)", bind, body)
    return db.execute(statement, params or None)


def fingerprint(db):
    digest = hashlib.sha256()
    tables = db.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1"
    )
    for (table,) in tables:
        digest.update(table.encode())
        statement = sql.SQL("SELECT to_jsonb(t)::text FROM {} t ORDER BY 1").format(
            sql.Identifier(table)
        )
        for (row,) in db.execute(statement):
            digest.update(row.encode())
    return digest.digest()


@contextmanager
def database():
    env = dotenv_values(ROOT / ".env")
    host = env["POSTGRES_HOST"]
    if host not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("Local PostgreSQL required")
    options = {
        "host": host,
        "port": env.get("POSTGRES_PORT", "5432"),
        "user": env["POSTGRES_USER"],
        "password": env["POSTGRES_PASSWORD"],
        "autocommit": True,
        "connect_timeout": 5,
        "options": "-c statement_timeout=5000 -c lock_timeout=5000",
    }
    name = "apiwatch_spike_" + uuid4().hex
    ident = sql.Identifier(name)

    def connect():
        conn = psycopg.connect(dbname=name, **options)
        if conn.info.dbname != name:
            conn.close()
            raise RuntimeError("Wrong database")
        return conn

    with psycopg.connect(dbname=env["POSTGRES_DB"], **options) as admin:
        before = fingerprint(admin)
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(ident))
        try:
            with connect() as db:
                assert db.info.server_version // 10000 == 16
                db.execute(DDL)
                yield db, connect
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(ident))
            assert before == fingerprint(admin)
            print(
                "Disposable database removed, all development table fingerprints unchanged"
            )


def seed(db, count=1):
    db.execute(
        "INSERT INTO users(id,email,password_hash) VALUES (1,'local@example.invalid','!')"
    )
    db.execute(
        """INSERT INTO monitors(id,owner_id,name,url)
                  SELECT i, 1, i::text, 'https://fixture.invalid' FROM generate_series(1,%s) i""",
        (count,),
    )


def claim(db, run, token):
    with db.transaction():
        rows = query(db, "claim", run, token, 70).fetchall()
        if rows:
            query(db, "abandon_on_claim", run)
        return rows
