import os
from dataclasses import dataclass

import pymysql


@dataclass(frozen=True)
class LegacySnapshot:
    members: list
    households: dict
    emails: dict
    phones: dict
    fobs: dict


def database_config():
    prefix = "MM_LEGACY_MYSQL"
    required = {
        "host": os.environ.get(f"{prefix}_HOST"),
        "user": os.environ.get(f"{prefix}_USER"),
        "password": os.environ.get(f"{prefix}_PASSWORD"),
        "database": os.environ.get(f"{prefix}_DB"),
    }
    missing = [
        f"{prefix}_{name.upper()}" for name, value in required.items() if not value
    ]
    if missing:
        raise RuntimeError(
            "Missing legacy database configuration: " + ", ".join(missing)
        )

    return {
        **required,
        "port": int(os.environ.get(f"{prefix}_PORT", "3306")),
        "connect_timeout": int(os.environ.get(f"{prefix}_CONNECT_TIMEOUT", "10")),
        "cursorclass": pymysql.cursors.DictCursor,
        "charset": "utf8mb4",
    }


def fetch_snapshot():
    connection = pymysql.connect(**database_config())
    with connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    m.MemberID,
                    m.HouseID,
                    m.FirstName,
                    m.LastName,
                    m.Suffix,
                    m.Birthdate,
                    m.Notes,
                    m.InitialJoinDate,
                    m.DisplayName,
                    m.MembersStatus,
                    h.Organization,
                    h.AddressLine1,
                    h.AddressLine2,
                    h.City,
                    h.State AS AddrState,
                    h.Country,
                    h.PostalCode
                FROM members m
                LEFT JOIN households h ON h.HouseID = m.HouseID
                ORDER BY m.MemberID
                """
            )
            members = cursor.fetchall()

            cursor.execute(
                """
                SELECT HouseID
                FROM households
                ORDER BY HouseID
                """
            )
            households = {row["HouseID"]: [] for row in cursor.fetchall()}

            cursor.execute(
                """
                SELECT e.MemberID, e.Email, e.`Primary`
                FROM emails e
                JOIN members m ON m.MemberID = e.MemberID
                WHERE e.Email IS NOT NULL
                  AND TRIM(e.Email) <> ''
                ORDER BY e.MemberID, LOWER(TRIM(e.Email))
                """
            )
            emails = {}
            for row in cursor.fetchall():
                emails.setdefault(row["MemberID"], []).append(row)

            cursor.execute(
                """
                SELECT p.MemberID, p.PhoneNum, p.PhoneID, p.`Primary`
                FROM phones p
                JOIN members m ON m.MemberID = p.MemberID
                WHERE p.PhoneNum IS NOT NULL
                  AND TRIM(p.PhoneNum) <> ''
                ORDER BY p.MemberID, p.`Primary` DESC, p.PhoneID
                """
            )
            phones = {}
            for row in cursor.fetchall():
                phones.setdefault(row["MemberID"], []).append(row)

            cursor.execute(
                """
                SELECT Owner, FobScanID, FobLabel
                FROM access_fobs
                WHERE Owner IS NOT NULL
                ORDER BY Owner, FobLabel
                """
            )
            fob_rows = cursor.fetchall()

    member_ids = {member["MemberID"] for member in members}
    fobs = {}
    for row in fob_rows:
        if row["Owner"] not in member_ids:
            continue
        fobs.setdefault(row["Owner"], []).append(row)

    for member in members:
        if member["HouseID"] in households:
            households[member["HouseID"]].append(member["MemberID"])

    return LegacySnapshot(
        members=members,
        households=households,
        emails=emails,
        phones=phones,
        fobs=fobs,
    )
