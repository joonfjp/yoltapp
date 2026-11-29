"""Lossless, independently readable blocks of timed transcript words."""

from __future__ import annotations

import json
import zlib
from collections.abc import Iterator, Sequence

import psycopg

from .ingest import Word

BLOCK_SIZE = 256  # also in schema.sql's constraints on transcript_word_blocks and compilation_items


def _put_int(buffer: bytearray, value: int) -> None:
    # Zigzag + base-128 varint keeps small signed deltas small.
    encoded = value * 2 if value >= 0 else -value * 2 - 1
    while encoded >= 128:
        buffer.append((encoded & 127) | 128)
        encoded >>= 7
    buffer.append(encoded)


def _get_int(data: bytes, offset: int) -> tuple[int, int]:
    encoded = shift = 0
    while offset < len(data) and shift <= 70:
        byte = data[offset]
        offset += 1
        encoded |= (byte & 127) << shift
        if byte < 128:
            return (encoded >> 1) ^ -(encoded & 1), offset
        shift += 7
    raise ValueError("Invalid transcript timing")


def encode(words: Sequence[Word]) -> bytes:
    """Format 1: start deltas, end corrections, then the exact UTF-8 tokens."""
    payload = bytearray()
    for previous, word in zip(words, words[1:]):
        _put_int(payload, word.start_ms - previous.start_ms)
    for word, following in zip(words, words[1:]):
        _put_int(payload, word.end_ms - following.start_ms)
    _put_int(payload, words[-1].end_ms - words[-1].start_ms)
    payload.extend(json.dumps([w.word for w in words], ensure_ascii=False, separators=(",", ":")).encode())
    return zlib.compress(payload)


def decode(first: int, last: int, start_ms: int, payload: bytes) -> list[Word]:
    data = zlib.decompress(payload)
    offset = 0
    starts = [start_ms]
    for _ in range(first, last):
        delta, offset = _get_int(data, offset)
        starts.append(starts[-1] + delta)
    ends = []
    for base in [*starts[1:], starts[-1]]:
        delta, offset = _get_int(data, offset)
        ends.append(base + delta)
    tokens = json.loads(data[offset:])
    if not isinstance(tokens, list) or any(not isinstance(token, str) for token in tokens):
        raise ValueError("Invalid transcript tokens")
    return [Word(first + i, token, start, end)
            for i, (token, start, end) in enumerate(zip(tokens, starts, ends, strict=True))]


def save(conn: psycopg.Connection, transcript_id: int, words: Sequence[Word]) -> None:
    with conn.cursor() as cur, cur.copy("""
        COPY transcript_word_blocks
        (transcript_version_id, first_seq, last_seq, start_ms, min_start_ms, payload) FROM STDIN
    """) as copy:
        for offset in range(0, len(words), BLOCK_SIZE):
            block = words[offset:offset + BLOCK_SIZE]
            if any(w.seq != offset + i for i, w in enumerate(block, 1)):
                raise ValueError(f"Transcript {transcript_id} has nonconsecutive word numbers")
            copy.write_row((transcript_id, block[0].seq, block[-1].seq, block[0].start_ms,
                            min(w.start_ms for w in block), encode(block)))


def read_all(conn: psycopg.Connection, transcript_id: int, before_ms: int | None = None) -> list[Word]:
    rows = conn.execute("""
        SELECT first_seq, last_seq, start_ms, payload FROM transcript_word_blocks
        WHERE transcript_version_id = %s AND (%s::bigint IS NULL OR min_start_ms < %s)
        ORDER BY first_seq
    """, (transcript_id, before_ms, before_ms))
    return [word for r in rows for word in decode(r["first_seq"], r["last_seq"], r["start_ms"], r["payload"])
            if before_ms is None or word.start_ms < before_ms]


def _block_starts(first: int, last: int) -> Iterator[int]:
    if first <= last:
        yield from range((max(first, 1) - 1) // BLOCK_SIZE * BLOCK_SIZE + 1, last + 1, BLOCK_SIZE)


def read_ranges(conn: psycopg.Connection, ranges: Sequence[tuple[int, int, int]]) -> list[list[Word]]:
    """Return words for each inclusive (transcript, first, last) range in order."""
    keys = {(version, start) for version, first, last in ranges for start in _block_starts(first, last)}
    if not keys:
        return [[] for _ in ranges]
    versions, starts = zip(*keys)
    blocks = {
        (r["transcript_version_id"], r["first_seq"]): decode(r["first_seq"], r["last_seq"], r["start_ms"], r["payload"])
        for r in conn.execute("""
            SELECT b.* FROM unnest(%s::bigint[], %s::integer[]) AS wanted(tv, first)
            JOIN transcript_word_blocks b ON b.transcript_version_id = wanted.tv AND b.first_seq = wanted.first
        """, (list(versions), list(starts)))
    }
    return [
        [word for start in _block_starts(first, last)
         for word in blocks.get((version, start), [])[max(0, first - start):last - start + 1]]
        for version, first, last in ranges
    ]
