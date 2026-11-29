import queue
import threading

import pytest

from gsanode.stream_credit import CreditCancelled, OwnedByteQueue, RetirementWindow


def test_oldest_retry_keeps_window_full_but_drain_can_progress():
    window = RetirementWindow(0, max_records=3, max_bytes=300)
    drain = OwnedByteQueue(max_records=2, max_bytes=200)
    for start in (0, 10, 20):
        window.admit(start, start + 10, 100)
    # B/C commit early: no durable contiguous prefix, so discovery must stop.
    for result in ('B', 'C'):
        drain.put(result, 100)
        token, item = drain.get()
        assert item == result
        drain.ack(token)
    window.retire(0)
    with pytest.raises(queue.Full):
        window.admit(30, 40, 100, timeout=0)
    # The oldest retry is already admitted, so drain does not need input credit.
    drain.put('A', 100)
    token, _ = drain.get()
    window.retire(30)
    drain.ack(token)
    window.admit(30, 40, 100, timeout=0)
    assert window.snapshot()['records'] == 1
    assert window.snapshot()['peak_bytes'] == 300


def test_queue_credit_survives_dequeue_and_byte_limit_wins():
    q = OwnedByteQueue(max_records=10, max_bytes=100)
    q.put('partial-batch', 70)
    token, _ = q.get()
    with pytest.raises(queue.Full):
        q.put('next', 31, timeout=0)
    q.ack(token)
    q.put('next', 100, timeout=0)
    with pytest.raises(KeyError):
        q.ack(token)
    with pytest.raises(ValueError):
        q.put('oversized', 101)


@pytest.mark.parametrize('kind', ['queue', 'window'])
def test_cancel_wakes_blocked_admission(kind):
    target = (OwnedByteQueue(max_records=1, max_bytes=100) if kind == 'queue'
              else RetirementWindow(0, max_records=1, max_bytes=100))
    def admit():
        if kind == 'queue':
            target.put('row', 100)
        else:
            target.admit(0, 10, 100)
    admit()
    errors = []
    def blocked():
        try:
            if kind == 'queue':
                target.put('next', 1)
            else:
                target.admit(10, 20, 1)
        except CreditCancelled:
            errors.append('cancelled')
    thread = threading.Thread(target=blocked)
    thread.start()
    target.close(); thread.join(1)
    assert not thread.is_alive()
    assert errors == ['cancelled']


def test_physical_boundaries_and_source_span_are_distinct():
    window = RetirementWindow(12, max_records=1, max_bytes=128)
    window.admit(12, 10 * 1024**3, 128)
    with pytest.raises(ValueError):
        window.retire(13)
    window.retire(10 * 1024**3)
    assert window.snapshot()['bytes'] == 0
    with pytest.raises(ValueError):
        window.admit(13, 14, 1)


def test_drain_reservations_precede_dispatch_and_survive_shutdown():
    drain = OwnedByteQueue(max_records=2, max_bytes=200)
    a, b = drain.reserve(100), drain.reserve(100)
    assert drain.snapshot()['reserved'] == 2
    with pytest.raises(queue.Full):
        drain.reserve(1, timeout=0)
    # No credit reacquisition after execution; even cancellation can drain.
    drain.close()
    drain.publish(b, 'B')
    token, item = drain.get()
    assert token == b and item == 'B'
    with pytest.raises(RuntimeError):
        drain.publish(b, 'B-again')
    drain.ack(b)
    drain.cancel_reservation(a)
    assert drain.snapshot()['bytes'] == 0
    assert drain.snapshot()['owned'] == 0


def test_byte_reader_skip_events_and_oldest_hole_integrate_with_durable_credit(tmp_path):
    from gsanode.byte_range_source import ByteRangeAccountSource
    from gsanode.local_ledger import ByteResultLedger
    raw = b'A----p\n\ninvalid\r' + b'x' * 4096 + b'\r\nB----p'
    source = tmp_path / 'input.txt'; source.write_bytes(raw)
    lines = list(ByteRangeAccountSource(source, 0, len(raw), max_line_bytes=64).iter_lines())
    window = RetirementWindow(0, max_records=5, max_bytes=5000)
    manifest = dict(task_id='offline', source_generation_id='generation', fixed_plan_id='plan',
                    logical_shard_id=0, range_start=0, range_end=len(raw), aligned_start=0,
                    route='full', limit=0, durability='process', parser_version=1, max_line_bytes=64)
    drain = OwnedByteQueue(max_records=2, max_bytes=2048)
    with ByteResultLedger(tmp_path / 'ledger.sqlite3', jsonl_path=tmp_path / 'result.jsonl',
                          manifest=manifest) as ledger:
        for line in lines:
            # Hold source metadata credit until a durable continuous prefix.
            window.admit(line.line_start_offset, line.next_line_start, 1000)
        def terminal(line):
            return dict(line_start_offset=line.line_start_offset, next_line_start=line.next_line_start,
                        kind=line.kind, content_bytes=line.content_bytes, preview=line.preview,
                        result=dict(email=line.account, status='stub'))
        for line in lines[1:]:
            reservation = drain.reserve(1024)
            drain.publish(reservation, terminal(line))
            token, result = drain.get()
            state = ledger.commit_batch([result])
            window.retire(state['next_safe_offset'])
            drain.ack(token)
        assert ledger.checkpoint()['next_safe_offset'] == 0
        assert window.snapshot()['records'] == 5
        assert drain.snapshot()['owned'] == 0
        reservation = drain.reserve(1024)
        drain.publish(reservation, terminal(lines[0]))
        token, result = drain.get()
        state = ledger.commit_batch([result], event=dict(reader_exhausted=True, stop_reason='file_eof',
                                                       actual_next_line_offset=len(raw)))
        window.retire(state['next_safe_offset'])
        drain.ack(token)
        assert state['shard_done']
        assert state['durable_valid_terminal'] == 2
        assert state['durable_skipped_terminal'] == 3
        assert window.snapshot()['records'] == window.snapshot()['bytes'] == 0
        assert drain.snapshot()['bytes'] == 0


def test_partial_batches_flush_without_waiting_for_full_input():
    q = OwnedByteQueue(max_records=10, max_bytes=1000)
    q.put('A', 100); q.put('B', 200)
    batch = q.get_batch(max_bytes=250, max_wait=10)
    assert [item for _, item in batch] == ['A']  # byte trigger, not 10s timeout
    assert q.snapshot()['bytes'] == 300  # batch is still charged to the writer
    q.ack(batch[0][0])
    batch = q.get_batch(max_wait=0)
    assert [item for _, item in batch] == ['B']  # immediate partial flush
    q.ack(batch[0][0])
    assert q.snapshot()['bytes'] == 0
    for i in range(3):
        q.put(i, 100)
    batch = q.get_batch(max_records=2, max_wait=10)
    assert len(batch) == 2
    q.close()
    batch += q.get_batch(max_wait=10)  # shutdown flushes the last partial
    assert len(batch) == 3
    for token, _ in batch:
        q.ack(token)


def test_partial_batch_time_trigger():
    import time
    q = OwnedByteQueue(max_records=10, max_bytes=1000)
    q.put('first', 100)
    start = time.monotonic()
    batch = q.get_batch(max_wait=0.02)
    elapsed = time.monotonic() - start
    assert len(batch) == 1
    assert 0.015 <= elapsed < 1
    q.ack(batch[0][0])
