import json
import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class ReviewRecord:
    draft_id: int
    revision: int


@dataclass(frozen=True)
class FrozenSample:
    receipt: str
    draft_id: int
    revision: int
    audio: bytes
    manifest: dict
    kind: str = 'normal'


def initialize_publish_schema(db: sqlite3.Connection) -> None:
    db.executescript('''
        CREATE TABLE IF NOT EXISTS reviews (
            draft_id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            PRIMARY KEY (draft_id, revision),
            FOREIGN KEY (draft_id, revision) REFERENCES revisions(draft_id, number)
        );
        CREATE TABLE IF NOT EXISTS frozen_samples (
            serial INTEGER PRIMARY KEY,
            draft_id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            audio BLOB NOT NULL,
            manifest_json TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'normal',
            FOREIGN KEY (draft_id, revision) REFERENCES reviews(draft_id, revision)
        );
    ''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(frozen_samples)')}
    if 'kind' not in columns:
        db.execute("ALTER TABLE frozen_samples ADD COLUMN kind TEXT NOT NULL DEFAULT 'normal'")


def load_review(db: sqlite3.Connection, draft_id: int, revision: int) -> ReviewRecord | None:
    row = db.execute('SELECT draft_id, revision FROM reviews WHERE draft_id = ? AND revision = ?',
                     (draft_id, revision)).fetchone()
    return None if row is None else ReviewRecord(*row)


def save_review(db: sqlite3.Connection, record: ReviewRecord) -> ReviewRecord:
    with db:
        db.execute('INSERT INTO reviews VALUES (?, ?) ON CONFLICT (draft_id, revision) DO NOTHING',
                   (record.draft_id, record.revision))
    return record


def _receipt(serial: int) -> str:
    return f'F{serial:06d}'


def save_frozen_sample(
    db: sqlite3.Connection, record: ReviewRecord, audio: bytes, manifest: dict, *, kind: str = 'normal'
) -> FrozenSample:
    payload = json.dumps(manifest, ensure_ascii=False, separators=(',', ':'))
    with db:
        cursor = db.execute('''
            INSERT INTO frozen_samples (draft_id, revision, audio, manifest_json, kind)
            VALUES (?, ?, ?, ?, ?)
        ''', (record.draft_id, record.revision, audio, payload, kind))
        serial = cursor.lastrowid
    return FrozenSample(_receipt(serial), record.draft_id, record.revision, audio,
                        json.loads(payload), kind)


def load_frozen_sample(db: sqlite3.Connection, receipt: str) -> FrozenSample | None:
    digits = receipt[1:]
    if not receipt.startswith('F') or not 6 <= len(digits) <= 19:
        return None
    if not digits.isascii() or not digits.isdecimal():
        return None
    serial = int(digits)
    if not 0 < serial <= 2**63 - 1 or _receipt(serial) != receipt:
        return None
    row = db.execute('''
        SELECT draft_id, revision, audio, manifest_json, kind FROM frozen_samples WHERE serial = ?
    ''', (serial,)).fetchone()
    if row is None:
        return None
    draft_id, revision, audio, manifest, kind = row
    return FrozenSample(receipt, draft_id, revision, audio, json.loads(manifest), kind)


def list_frozen_samples(db: sqlite3.Connection, kind: str) -> tuple[FrozenSample, ...]:
    rows = db.execute('''
        SELECT serial, draft_id, revision, audio, manifest_json, kind
        FROM frozen_samples WHERE kind = ? ORDER BY serial
    ''', (kind,))
    samples = []
    for serial, draft_id, revision, audio, manifest, stored_kind in rows:
        samples.append(FrozenSample(_receipt(serial), draft_id, revision, audio,
                                    json.loads(manifest), stored_kind))
    return tuple(samples)


def save_marked_frozen_sample(
    db: sqlite3.Connection,
    record: ReviewRecord,
    manifest: dict,
    mark_audio,
) -> FrozenSample:
    """可回查发行：在同一事务内按领取序号生成带标记音频后落库。"""
    payload = json.dumps(manifest, ensure_ascii=False, separators=(',', ':'))
    with db:
        cursor = db.execute('''
            INSERT INTO frozen_samples (draft_id, revision, audio, manifest_json, kind)
            VALUES (?, ?, CAST('' AS BLOB), ?, 'trace')
        ''', (record.draft_id, record.revision, payload))
        serial = cursor.lastrowid
        audio = mark_audio(serial)
        db.execute('UPDATE frozen_samples SET audio = ? WHERE serial = ?', (audio, serial))
    return FrozenSample(_receipt(serial), record.draft_id, record.revision, audio,
                        json.loads(payload), 'trace')
