"""Compact, append-only storage behind the v12 ``audit_change`` interface.

Register the functions on *each* reader and writer, before using the schema.
Enable only on a new database or a separately verified, offline copy, never
on the live source. The caller owns path isolation and publication. A savepoint
makes enable atomic: outside a transaction it commits on success; inside one
it neither commits nor rolls back the caller's other work. Use an idle
connection (no active statements) with foreign_keys ON.
"""

import struct
import zlib

import apsw


# Wire format v1: version, two big-endian UTF-8 byte counts (not character
# counts), then one checksummed zlib stream over before || after. Never edit
# this dictionary in place: old, immutable records need these exact bytes.
_HEADER = struct.Struct(">BII")
_NULL = 0xFFFFFFFF
_DICT = (
    b'{"name":"","birth_date":null,"school_type":null,"school_name":null,'
    b'"grade":null,"class_name":null,"household_head_name":null,'
    b'"relationship_to_child":null,"jurisdiction":null,"provider":null,'
    b'"road_address":null,"detail_address":null,"telephone":null,'
    b'"mobile_phone":null,"note":null,"custom_values":{},'
    b'"delivery_settings":{},"lunch_period":{"starts_on":"","ends_on":null}}'
)


def _pack(before: str | None, after: str | None) -> bytes:
    left = b"" if before is None else before.encode("utf-8")
    right = b"" if after is None else after.encode("utf-8")
    header = _HEADER.pack(
        1, _NULL if before is None else len(left), _NULL if after is None else len(right)
    )
    encoder = zlib.compressobj(level=6, zdict=_DICT)
    return b"".join((header, encoder.compress(left), encoder.compress(right), encoder.flush()))


def _text(blob: bytes, side: int) -> str | None:
    if not isinstance(blob, bytes) or len(blob) < _HEADER.size or side not in (0, 1):
        raise ValueError("invalid compact audit frame")
    version, left, right = _HEADER.unpack_from(blob)
    # SQLite's hard maximum TEXT length is 2**31 - 1, independent of the
    # (usually smaller) configured connection limit. No fixed JSON-size cap.
    if version != 1 or any(n != _NULL and n > 0x7FFFFFFF for n in (left, right)):
        raise ValueError("unsupported compact audit frame")
    if (left if side == 0 else right) == _NULL:
        return None
    split = 0 if left == _NULL else left
    total = split + (0 if right == _NULL else right)
    decoder = zlib.decompressobj(zdict=_DICT)
    raw = decoder.decompress(memoryview(blob)[_HEADER.size :], total + 1)
    if len(raw) != total or not decoder.eof or decoder.unused_data:
        raise ValueError("damaged compact audit frame")
    view = memoryview(raw)
    return str(view[:split] if side == 0 else view[split:], "utf-8")


def register_compact_functions(conn: apsw.Connection) -> None:
    """Install pure format-v1 functions; no trusted_schema change is needed."""
    for name, fn in (("compact_audit_pack_v1", _pack), ("compact_audit_text_v1", _text)):
        conn.create_scalar_function(
            name, fn, 2, deterministic=True, flags=apsw.SQLITE_INNOCUOUS
        )


def compact_snapshot_rows(conn: apsw.Connection, sequence: int | None, kinds: tuple[str, ...] | None):
    if kinds == ():
        return ()
    cutoff = "" if sequence is None else "AND x.rev <= ?"
    selection = "" if kinds is None else "AND e.entity_kind IN (" + ",".join("?" for _ in kinds) + ")"
    bindings = (() if sequence is None else (sequence,)) + (kinds or ())
    # Drive both indexed seeks from the entity dictionary. Only the selected
    # image is unpacked, and first appearance still determines roster order.
    return conn.execute(f"""
        SELECT e.entity_kind, e.entity_id, last.after_json
        FROM compact_audit_entity AS e
        CROSS JOIN compact_audit_row AS last
        CROSS JOIN compact_audit_row AS first
        WHERE last.entity = e.entity AND last.rev = (
            SELECT x.rev FROM compact_audit_row AS x WHERE x.entity = e.entity {cutoff}
            ORDER BY x.rev DESC LIMIT 1)
        AND first.entity = e.entity AND first.rev = (
            SELECT x.rev FROM compact_audit_row AS x WHERE x.entity = e.entity
            ORDER BY x.rev LIMIT 1)
        AND last.operation != 'delete' {selection}
        ORDER BY first.rev, first.ordinal
    """, bindings)


_TABLES = (
    """CREATE TABLE main.compact_audit_entity (
        entity INTEGER PRIMARY KEY CHECK(entity >= 1),
        entity_kind TEXT NOT NULL CHECK(length(trim(entity_kind)) > 0),
        entity_id TEXT NOT NULL CHECK(length(entity_id) = 36),
        UNIQUE(entity_kind, entity_id)
    ) STRICT""",
    """CREATE TABLE main.compact_audit_row (
        rev INTEGER NOT NULL REFERENCES revision(sequence),
        ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
        entity INTEGER NOT NULL REFERENCES compact_audit_entity(entity),
        operation TEXT NOT NULL CHECK(operation IN ('insert', 'update', 'delete')),
        payload BLOB NOT NULL,
        before_json TEXT GENERATED ALWAYS AS (compact_audit_text_v1(payload, 0)) VIRTUAL,
        after_json TEXT GENERATED ALWAYS AS (compact_audit_text_v1(payload, 1)) VIRTUAL,
        PRIMARY KEY(rev, ordinal),
        UNIQUE(entity, rev),
        CHECK(before_json IS NULL OR (json_valid(before_json) AND json_type(before_json) = 'object')),
        CHECK(after_json IS NULL OR (json_valid(after_json) AND json_type(after_json) = 'object')),
        CHECK((operation = 'insert' AND before_json IS NULL AND after_json IS NOT NULL)
           OR (operation = 'delete' AND before_json IS NOT NULL AND after_json IS NULL)
           OR (operation = 'update' AND before_json IS NOT NULL AND after_json IS NOT NULL))
    ) STRICT, WITHOUT ROWID""",
)

_READ = """SELECT r.revision_id, c.ordinal, e.entity_kind, e.entity_id,
                  c.operation, c.before_json, c.after_json
           FROM compact_audit_row AS c
           JOIN revision AS r ON r.sequence = c.rev
           JOIN compact_audit_entity AS e ON e.entity = c.entity"""

_INTERFACE = (
    "CREATE VIEW main.audit_change AS " + _READ,
    """CREATE TRIGGER main.audit_change_insert INSTEAD OF INSERT ON audit_change BEGIN
        INSERT INTO compact_audit_entity(entity_kind, entity_id)
            SELECT NEW.entity_kind, NEW.entity_id WHERE NOT EXISTS (
                SELECT 1 FROM compact_audit_entity
                WHERE entity_kind = NEW.entity_kind AND entity_id = NEW.entity_id);
        INSERT INTO compact_audit_row(rev, ordinal, entity, operation, payload)
            VALUES ((SELECT sequence FROM revision WHERE revision_id = NEW.revision_id),
                    NEW.ordinal,
                    (SELECT entity FROM compact_audit_entity
                     WHERE entity_kind = NEW.entity_kind AND entity_id = NEW.entity_id),
                    NEW.operation,
                    CASE WHEN typeof(NEW.before_json) IN ('text','null')
                              AND typeof(NEW.after_json) IN ('text','null')
                         THEN compact_audit_pack_v1(NEW.before_json, NEW.after_json)
                         ELSE RAISE(ABORT, 'audit images must be JSON text or NULL') END);
    END""",
    """CREATE TRIGGER main.audit_change_no_insert_after_seal BEFORE INSERT ON compact_audit_row
       WHEN EXISTS (SELECT 1 FROM revision AS r JOIN revision_seal AS s USING(revision_id)
                    WHERE r.sequence = NEW.rev)
       BEGIN SELECT RAISE(ABORT, 'sealed revision cannot accept audit changes'); END""",
    # REPLACE can implicitly delete without firing DELETE triggers when
    # recursive_triggers is OFF. Guard the physical keys as well as the view.
    """CREATE TRIGGER main.compact_audit_row_no_replace BEFORE INSERT ON compact_audit_row
       WHEN EXISTS (SELECT 1 FROM compact_audit_row WHERE rev = NEW.rev AND ordinal = NEW.ordinal)
         OR EXISTS (SELECT 1 FROM compact_audit_row WHERE entity = NEW.entity AND rev = NEW.rev)
       BEGIN SELECT RAISE(ABORT, 'duplicate audit change'); END""",
    """CREATE TRIGGER main.compact_audit_entity_no_replace BEFORE INSERT ON compact_audit_entity
       WHEN EXISTS (SELECT 1 FROM compact_audit_entity WHERE entity = NEW.entity)
         OR EXISTS (SELECT 1 FROM compact_audit_entity
                    WHERE entity_kind = NEW.entity_kind AND entity_id = NEW.entity_id)
       BEGIN SELECT RAISE(ABORT, 'duplicate audit entity'); END""",
) + tuple(
    f"CREATE TRIGGER main.{target}_no_{action.lower()} {timing} {action} ON {target} "
    "BEGIN SELECT RAISE(ABORT, 'audit change rows are immutable'); END"
    for target, timing in (
        ("audit_change", "INSTEAD OF"),
        ("compact_audit_row", "BEFORE"),
        ("compact_audit_entity", "BEFORE"),
    )
    for action in ("UPDATE", "DELETE")
)

# Ordered final DDL (also usable as migration checksum input).
FORMAT_SQL = _TABLES + _INTERFACE


def _copy_and_verify(conn: apsw.Connection) -> None:
    conn.execute("""INSERT INTO main.compact_audit_entity(entity_kind, entity_id)
                    SELECT DISTINCT entity_kind, entity_id FROM main.audit_change""")
    # Scalar key lookups: an orphan becomes a NOT NULL violation, never a
    # silently omitted row. Stream payloads through SQLite, not a Python list.
    conn.execute("""INSERT INTO main.compact_audit_row(rev, ordinal, entity, operation, payload)
                    SELECT (SELECT sequence FROM main.revision WHERE revision_id = a.revision_id),
                           a.ordinal, (SELECT entity FROM main.compact_audit_entity
                                       WHERE entity_kind = a.entity_kind AND entity_id = a.entity_id),
                           a.operation, compact_audit_pack_v1(a.before_json, a.after_json)
                    FROM main.audit_change AS a""")
    # The new tables started empty and the insert is 1:1. Compare the actual
    # decoded projection, including NULLs and exact text, before dropping v12.
    mismatch = conn.execute(f"""SELECT 1 FROM main.audit_change AS old
        WHERE NOT EXISTS (SELECT 1 FROM ({_READ}) AS new
            WHERE new.revision_id = old.revision_id AND new.ordinal = old.ordinal
              AND new.entity_kind IS old.entity_kind AND new.entity_id IS old.entity_id
              AND new.operation IS old.operation AND new.before_json IS old.before_json
              AND new.after_json IS old.after_json) LIMIT 1""").fetchone()
    if mismatch:
        raise ValueError("compact audit round-trip verification failed")


def enable_compact_audit(conn: apsw.Connection) -> None:
    """Install once; the caller supplies the v12 revision and seal schema.

    Registers the UDFs on this connection too. On an empty DB the parent may
    create revision/revision_seal later, before first use. On an isolated v12
    copy the sealed history is transferred before the new insert guard exists.
    No rename: triggers on other tables keep referring to ``audit_change``.
    """
    if not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise ValueError("compact audit requires foreign_keys=ON")
    register_compact_functions(conn)
    conn.execute("SAVEPOINT install_compact_audit")
    try:
        old = conn.execute(
            "SELECT type FROM main.sqlite_schema WHERE name = 'audit_change' COLLATE NOCASE"
        ).fetchone()
        if old not in (None, ("table",)):
            raise ValueError("expected a new database or the v12 audit_change table")
        for statement in _TABLES:
            conn.execute(statement)
        if old:
            _copy_and_verify(conn)
            conn.execute("DROP TABLE main.audit_change")
        for statement in _INTERFACE:
            conn.execute(statement)
        conn.execute("RELEASE install_compact_audit")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO install_compact_audit")
            conn.execute("RELEASE install_compact_audit")
        raise
