"""Rewrap a fixture crop or inspect the ordinary-issue ambiguity in memory."""
import argparse
import io
import json
import sqlite3
import wave
from contextlib import closing
from pathlib import Path

from edit.drafts import create_draft
from edit.store import initialize_edit_schema
from publish.freeze import freeze_revision
from publish.review import confirm_review
from publish.store import initialize_publish_schema
from sources.credits import NamedExcerpt, SourceCredit
from sources.intake import register_recording
from sources.ranges import BeatRange
from sources.store import initialize_source_schema


def crop_wave(payload: bytes, start: int, end: int) -> bytes:
    output = io.BytesIO()
    with wave.open(io.BytesIO(payload), "rb") as source:
        if not 0 <= start < end <= source.getnframes():
            raise ValueError("采样区间须落在原 WAV 内")
        source.setpos(start)
        frames = source.readframes(end - start)
        if len(frames) != (end - start) * source.getsampwidth() * source.getnchannels():
            raise ValueError("原 WAV 的样本不完整")
        with wave.open(output, "wb") as target:
            target.setparams(source.getparams())
            target.writeframes(frames)
    return output.getvalue()


def pcm(payload: bytes) -> bytes:
    with wave.open(io.BytesIO(payload), "rb") as source:
        return source.readframes(source.getnframes())


def ordinary_pair():
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        initialize_source_schema(db)
        initialize_edit_schema(db)
        initialize_publish_schema(db)
        register_recording(db, "O", ("同声", "同声"),
                           SourceCredit("林阿婆", "桂桥文化站", "访谈卡 GQ-TRACE"),
                           (NamedExcerpt("前半", BeatRange(0, 1)), NamedExcerpt("后半", BeatRange(1, 2))))
        draft = create_draft(db, "展位试听", "O", BeatRange(0, 2), 0)
        confirm_review(db, draft.draft_id, draft.number)
        return tuple(freeze_revision(db, draft.draft_id, draft.number) for _ in range(2))


def show_ambiguity() -> None:
    first, second = ordinary_pair()
    cut = pcm(crop_wave(second.audio, 1637, 2437))
    found = []
    for sample in (first, second):
        original = pcm(sample.audio)
        for offset in range(0, len(original) - len(cut) + 1, 2):
            if original[offset:offset + len(cut)] == cut:
                found.append([sample.receipt, offset // 2, (offset + len(cut)) // 2])
    required = [[sample.receipt, start, start + 800]
                for sample in (first, second) for start in (37, 1637)]
    if first.receipt == second.receipt or first.audio != second.audio or not all(row in found for row in required):
        raise AssertionError(found)
    print(json.dumps({"cut_from": [second.receipt, 1637, 2437], "matching_intervals": found}, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    modes.add_parser("ambiguity")
    crop = modes.add_parser("crop")
    crop.add_argument("source", type=Path)
    crop.add_argument("start", type=int)
    crop.add_argument("end", type=int)
    crop.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "ambiguity":
        show_ambiguity()
    else:
        args.output.write_bytes(crop_wave(args.source.read_bytes(), args.start, args.end))


if __name__ == "__main__":
    main()
