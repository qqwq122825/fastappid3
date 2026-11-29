import random

import pytest

from gsanode.byte_range_source import (
    ByteRangeAccountSource, LineKind, UnsupportedSourceEncoding,
    plan_byte_shards,
)


def collect(path, starts, *, max_line_bytes=65536):
    size = path.stat().st_size
    ends = starts[1:] + [size]
    return [line for start, end in zip(starts, ends)
            for line in ByteRangeAccountSource(
                path, start, end, max_line_bytes=max_line_bytes,
                scan_buffer_bytes=1024).iter_lines()]


def oracle(raw):
    rows = []
    start = 0
    index = 0
    while index < len(raw):
        if raw[index:index + 2] == b'\r\n':
            rows.append((start, index + 2)); index += 2; start = index
        elif raw[index:index + 1] in (b'\r', b'\n'):
            rows.append((start, index + 1)); index += 1; start = index
        else:
            index += 1
    if start < len(raw):
        rows.append((start, len(raw)))
    return rows


@pytest.mark.parametrize('raw,split,expected', [
    (b'A----1\nB----2\n', 7, [(0, 7), (7, 14)]),
    (b'A----1\r\nB----2\r\n', 7, [(0, 8), (8, 16)]),
    (b'A----1\rB----2', 7, [(0, 7), (7, 13)]),
])
def test_exact_line_start_is_not_skipped(tmp_path, raw, split, expected):
    path = tmp_path / 'a.txt'; path.write_bytes(raw)
    rows = collect(path, [0, split])
    assert [(r.line_start_offset, r.next_line_start) for r in rows] == expected


def test_crlf_middle_does_not_create_empty_line(tmp_path):
    path = tmp_path / 'a.txt'; path.write_bytes(b'A----1\r\nB----2\r\n')
    rows = collect(path, [0, 7])
    assert [r.account for r in rows] == ['A', 'B']


def test_bom_belongs_to_first_line_and_only_bom_is_empty(tmp_path):
    path = tmp_path / 'a.txt'; path.write_bytes(b'\xef\xbb\xbfA----1\nB----2')
    rows = collect(path, [0, 1, 2, 3, 5])
    assert [(r.line_start_offset, r.account) for r in rows] == [(0, 'A'), (10, 'B')]
    path.write_bytes(b'\xef\xbb\xbf')
    rows = collect(path, [0])
    assert len(rows) == 1 and rows[0].kind is LineKind.EMPTY
    assert (rows[0].line_start_offset, rows[0].next_line_start) == (0, 3)


def test_invalid_utf8_and_oversized_are_bounded_terminal_lines(tmp_path):
    path = tmp_path / 'a.txt'
    path.write_bytes(b'bad\xff----x\n' + b'a' * 10000 + b'----x\nOK----p')
    rows = collect(path, [0], max_line_bytes=64)
    assert [r.kind for r in rows] == [LineKind.INVALID, LineKind.OVERSIZED, LineKind.VALID]
    assert rows[1].content_bytes == 10005
    assert len(rows[1].preview.encode('utf-8')) <= 256


@pytest.mark.parametrize('bom', [b'\xff\xfe', b'\xfe\xff',
                                 b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff'])
def test_utf16_and_utf32_are_rejected(tmp_path, bom):
    path = tmp_path / 'a.txt'; path.write_bytes(bom + b'x')
    with pytest.raises(UnsupportedSourceEncoding):
        list(ByteRangeAccountSource(path, 0, path.stat().st_size).iter_lines())


def test_random_shards_equal_independent_oracle(tmp_path):
    rng = random.Random(20261129)
    for case in range(80):
        pieces = []
        for row in range(rng.randrange(0, 40)):
            payload = (f'u{case}_{row}----p{row}').encode()
            pieces.append(payload + rng.choice([b'\n', b'\r', b'\r\n']))
        if rng.choice([False, True]) and pieces:
            pieces[-1] = pieces[-1].rstrip(b'\r\n')
        raw = b''.join(pieces)
        path = tmp_path / f'{case}.txt'; path.write_bytes(raw)
        points = sorted({0, *(rng.randrange(len(raw) + 1)
                             for _ in range(rng.randrange(1, 12)))})
        rows = collect(path, points)
        actual = [(r.line_start_offset, r.next_line_start) for r in rows]
        assert actual == oracle(raw)
        assert len({r.line_start_offset for r in rows}) == len(rows)


def test_planner_exact_ranges_and_concurrency(tmp_path):
    path = tmp_path / 'a.txt'; path.write_bytes(b'x' * 101)
    plan = plan_byte_shards(path, processes=12, total_concurrency=2000)
    assert len(plan.shards) == 12
    assert sum(s.threads for s in plan.shards) == 2000
    assert [s.threads for s in plan.shards] == [167] * 8 + [166] * 4
    assert plan.shards[0].range_start == 0
    assert plan.shards[-1].range_end == 101
    assert all(a.range_end == b.range_start
               for a, b in zip(plan.shards, plan.shards[1:]))
    manifest = tmp_path / 'plan.json'
    plan.save(manifest)
    loaded = type(plan).load(manifest)
    assert loaded == plan
    assert loaded.fixed_plan_id == plan.fixed_plan_id


def test_empty_file_has_no_shards_or_lines(tmp_path):
    path = tmp_path / 'empty.txt'; path.write_bytes(b'')
    plan = plan_byte_shards(path, processes=8, total_concurrency=1000)
    assert plan.shards == ()
    assert list(ByteRangeAccountSource(path, 0, 0).iter_lines()) == []


def test_physical_offsets_not_dense_ids_feed_byte_retirement(tmp_path):
    from gsanode import ByteResultLedger
    raw = b'\xef\xbb\xbf\r\na----p\rbroken\n\xff----p\r\n' + b'x' * 200 + b'\n'
    path = tmp_path / 'input.txt'; path.write_bytes(raw)
    lines = collect(path, [0], max_line_bytes=64)
    plan = plan_byte_shards(path, processes=1, total_concurrency=1)
    manifest = dict(task_id='fixture', source_generation_id=plan.source.generation_id,
                    fixed_plan_id=plan.fixed_plan_id, logical_shard_id=0,
                    range_start=0, range_end=len(raw), aligned_start=0,
                    route='full', limit=0, durability='process', parser_version=1, max_line_bytes=64)
    with ByteResultLedger(tmp_path / 'db', jsonl_path=tmp_path / 'out.jsonl', manifest=manifest) as ledger:
        for line in reversed(lines):
            state = ledger.commit_batch([dict(line_start_offset=line.line_start_offset,
                next_line_start=line.next_line_start, kind=line.kind,
                result=dict(email=line.account, status='stub'))])
            if line.line_start_offset:
                assert state['next_safe_offset'] == 0
        assert state['next_safe_offset'] == len(raw)
        assert state['durable_valid_terminal'] == 1
        assert state['durable_skipped_terminal'] == 4
        assert state['retired_prefix_physical'] == len(lines)
