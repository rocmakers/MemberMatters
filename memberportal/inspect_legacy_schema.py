"""Inspect legacy databases without reading member-identifying row values.

The script inspects table/column/index/foreign-key metadata, row counts, and
selected low-cardinality status-like columns. It never exports names, emails,
phone numbers, addresses, notes, or credential values.

Member-management database:
    MM_LEGACY_MYSQL_HOST
    MM_LEGACY_MYSQL_PORT (optional, default 3306)
    MM_LEGACY_MYSQL_USER
    MM_LEGACY_MYSQL_PASSWORD
    MM_LEGACY_MYSQL_DB

Separate access-control database:
    MM_LEGACY_ACCESS_MYSQL_DB
    MM_LEGACY_ACCESS_MYSQL_HOST (optional; falls back to member DB host)
    MM_LEGACY_ACCESS_MYSQL_PORT (optional; falls back to member DB port)
    MM_LEGACY_ACCESS_MYSQL_USER (optional; falls back to member DB user)
    MM_LEGACY_ACCESS_MYSQL_PASSWORD (optional; falls back to member DB password)

Examples:
    python inspect_legacy_schema.py > legacy-schema-report.json
    python inspect_legacy_schema.py --source both --output legacy-schema-report.json
    python inspect_legacy_schema.py --source access --include-table t_b_Consumer
    python inspect_legacy_schema.py --all-tables --output legacy-schema-all.json

The database account only needs read access to the selected database and its
information_schema metadata. Reusing the existing legacy read-only account is
recommended.
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

import pymysql


TABLE_KEYWORDS = (
    "member",
    "house",
    "email",
    "phone",
    "fob",
    "card",
    "consumer",
    "credential",
    "access",
)

DISTRIBUTION_PATTERNS = (
    re.compile(r"status$", re.IGNORECASE),
    re.compile(r"state$", re.IGNORECASE),
    re.compile(r"type$", re.IGNORECASE),
    re.compile(r"^primary$", re.IGNORECASE),
    re.compile(r"^active$", re.IGNORECASE),
    re.compile(r"active$", re.IGNORECASE),
    re.compile(r"enabled$", re.IGNORECASE),
    re.compile(r"current$", re.IGNORECASE),
    re.compile(r"default$", re.IGNORECASE),
    re.compile(r"privilege", re.IGNORECASE),
)

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_$]+$")
MAX_DISTRIBUTION_VALUES = 100


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        choices=("member", "access", "both"),
        default="member",
        help="Legacy database source to inspect (default: member).",
    )
    parser.add_argument(
        "--include-table",
        action="append",
        default=[],
        help="Inspect an exact additional table name. May be repeated.",
    )
    parser.add_argument(
        "--all-tables",
        action="store_true",
        help="Inspect every table in the selected database.",
    )
    parser.add_argument(
        "--output",
        help="Write JSON report to this path instead of stdout.",
    )
    return parser.parse_args(argv)


def database_config(source):
    if source == "member":
        prefix = "MM_LEGACY_MYSQL"
        values = {
            "host": os.environ.get(f"{prefix}_HOST"),
            "port": os.environ.get(f"{prefix}_PORT", "3306"),
            "user": os.environ.get(f"{prefix}_USER"),
            "password": os.environ.get(f"{prefix}_PASSWORD"),
            "database": os.environ.get(f"{prefix}_DB"),
        }
        missing = [
            name
            for name, value in (
                (f"{prefix}_HOST", values["host"]),
                (f"{prefix}_USER", values["user"]),
                (f"{prefix}_PASSWORD", values["password"]),
                (f"{prefix}_DB", values["database"]),
            )
            if not value
        ]
    else:
        prefix = "MM_LEGACY_ACCESS_MYSQL"
        fallback = "MM_LEGACY_MYSQL"
        values = {
            "host": os.environ.get(f"{prefix}_HOST")
            or os.environ.get(f"{fallback}_HOST"),
            "port": (
                os.environ.get(f"{prefix}_PORT")
                or os.environ.get(f"{fallback}_PORT", "3306")
            ),
            "user": os.environ.get(f"{prefix}_USER")
            or os.environ.get(f"{fallback}_USER"),
            "password": os.environ.get(f"{prefix}_PASSWORD")
            or os.environ.get(f"{fallback}_PASSWORD"),
            "database": os.environ.get(f"{prefix}_DB"),
        }
        missing = [
            name
            for name, value in (
                (f"{prefix}_HOST or {fallback}_HOST", values["host"]),
                (f"{prefix}_USER or {fallback}_USER", values["user"]),
                (f"{prefix}_PASSWORD or {fallback}_PASSWORD", values["password"]),
                (f"{prefix}_DB", values["database"]),
            )
            if not value
        ]

    if missing:
        raise RuntimeError("Missing configuration: " + ", ".join(missing))

    try:
        port = int(values["port"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{prefix}_PORT must be an integer") from exc

    return {
        "host": values["host"],
        "port": port,
        "user": values["user"],
        "password": values["password"],
        "database": values["database"],
        "cursorclass": pymysql.cursors.DictCursor,
        "connect_timeout": int(
            os.environ.get(f"{prefix}_CONNECT_TIMEOUT")
            or os.environ.get("MM_LEGACY_MYSQL_CONNECT_TIMEOUT", "10")
        ),
    }


def quote_identifier(value):
    if not IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"Unsafe database identifier: {value!r}")
    return f"`{value}`"


def is_candidate_table(table_name, included_tables):
    lowered = table_name.lower()
    return table_name in included_tables or any(
        keyword in lowered for keyword in TABLE_KEYWORDS
    )


def should_report_distribution(column_name):
    return any(pattern.search(column_name) for pattern in DISTRIBUTION_PATTERNS)


def fetch_table_names(cursor, database, included_tables, include_all):
    cursor.execute(
        """
        SELECT TABLE_NAME
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
          AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_NAME
        """,
        (database,),
    )
    all_tables = [row["TABLE_NAME"] for row in cursor.fetchall()]
    missing = sorted(set(included_tables) - set(all_tables))
    selected = [
        table_name
        for table_name in all_tables
        if include_all or is_candidate_table(table_name, set(included_tables))
    ]
    return selected, missing


def fetch_columns(cursor, database, table_name):
    cursor.execute(
        """
        SELECT
            COLUMN_NAME,
            ORDINAL_POSITION,
            COLUMN_TYPE,
            IS_NULLABLE,
            COLUMN_KEY,
            EXTRA
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
        ORDER BY ORDINAL_POSITION
        """,
        (database, table_name),
    )
    return [
        {
            "name": row["COLUMN_NAME"],
            "type": row["COLUMN_TYPE"],
            "nullable": row["IS_NULLABLE"] == "YES",
            "key": row["COLUMN_KEY"],
            "extra": row["EXTRA"],
        }
        for row in cursor.fetchall()
    ]


def fetch_indexes(cursor, database, table_name):
    cursor.execute(
        """
        SELECT
            INDEX_NAME,
            NON_UNIQUE,
            SEQ_IN_INDEX,
            COLUMN_NAME,
            SUB_PART
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
        ORDER BY INDEX_NAME, SEQ_IN_INDEX
        """,
        (database, table_name),
    )
    indexes = {}
    for row in cursor.fetchall():
        index = indexes.setdefault(
            row["INDEX_NAME"],
            {
                "name": row["INDEX_NAME"],
                "unique": not bool(row["NON_UNIQUE"]),
                "columns": [],
            },
        )
        column = row["COLUMN_NAME"]
        if row["SUB_PART"] is not None:
            column = f"{column}({row['SUB_PART']})"
        index["columns"].append(column)
    return list(indexes.values())


def fetch_foreign_keys(cursor, database, table_name):
    cursor.execute(
        """
        SELECT
            CONSTRAINT_NAME,
            COLUMN_NAME,
            REFERENCED_TABLE_NAME,
            REFERENCED_COLUMN_NAME
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
          AND REFERENCED_TABLE_NAME IS NOT NULL
        ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION
        """,
        (database, table_name),
    )
    return [
        {
            "name": row["CONSTRAINT_NAME"],
            "column": row["COLUMN_NAME"],
            "referenced_table": row["REFERENCED_TABLE_NAME"],
            "referenced_column": row["REFERENCED_COLUMN_NAME"],
        }
        for row in cursor.fetchall()
    ]


def fetch_distribution(cursor, table_name, column_name):
    safe_table = quote_identifier(table_name)
    safe_column = quote_identifier(column_name)
    cursor.execute(
        f"""
        SELECT {safe_column} AS value, COUNT(*) AS count
        FROM {safe_table}
        GROUP BY {safe_column}
        ORDER BY COUNT(*) DESC, {safe_column}
        LIMIT %s
        """,
        (MAX_DISTRIBUTION_VALUES + 1,),
    )
    rows = cursor.fetchall()
    return {
        "column": column_name,
        "truncated": len(rows) > MAX_DISTRIBUTION_VALUES,
        "values": [
            {"value": row["value"], "count": row["count"]}
            for row in rows[:MAX_DISTRIBUTION_VALUES]
        ],
    }


def inspect_table(cursor, database, table_name):
    columns = fetch_columns(cursor, database, table_name)
    safe_table = quote_identifier(table_name)
    cursor.execute(f"SELECT COUNT(*) AS row_count FROM {safe_table}")
    row_count = cursor.fetchone()["row_count"]

    distributions = []
    for column in columns:
        if should_report_distribution(column["name"]):
            distributions.append(fetch_distribution(cursor, table_name, column["name"]))

    return {
        "name": table_name,
        "row_count": row_count,
        "columns": columns,
        "indexes": fetch_indexes(cursor, database, table_name),
        "foreign_keys": fetch_foreign_keys(cursor, database, table_name),
        "safe_value_distributions": distributions,
    }


def inspect_source(source, included_tables, include_all):
    config = database_config(source)
    connection_values = {
        key: value for key, value in config.items() if key != "database"
    }

    conn = pymysql.connect(
        database=config["database"],
        **connection_values,
    )
    with conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT VERSION() AS version")
            mysql_version = cursor.fetchone()["version"]
            selected, missing = fetch_table_names(
                cursor, config["database"], included_tables, include_all
            )
            tables = [
                inspect_table(cursor, config["database"], table_name)
                for table_name in selected
            ]

    return {
        "source": source,
        "database": config["database"],
        "mysql_version": mysql_version,
        "inspected_tables": tables,
        "missing_requested_tables": missing,
    }


def build_report(args):
    sources = ("member", "access") if args.source == "both" else (args.source,)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "privacy": {
            "contains_member_rows": False,
            "excluded": [
                "names",
                "emails",
                "phone numbers",
                "addresses",
                "birthdates",
                "notes",
                "card/fob values",
            ],
            "note": (
                "Review custom column names before sharing. The report includes "
                "only schema metadata, row counts, and selected status-like "
                "value distributions."
            ),
        },
        "sources": [
            inspect_source(source, args.include_table, args.all_tables)
            for source in sources
        ],
    }


def main(argv=None):
    args = parse_args(argv)
    try:
        report = build_report(args)
    except (pymysql.MySQLError, RuntimeError, ValueError) as exc:
        print(f"Legacy schema inspection failed: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(report, indent=2, sort_keys=True, default=str) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as output:
            output.write(rendered)
        print(f"Wrote legacy schema report: {args.output}", file=sys.stderr)
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
