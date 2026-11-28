import pytest
from qtrade_winagent import wechat_read_page as page
from test_read_core import WINDOW, fetcher, read, row

def test_repeated_full_page_cannot_report_success():
    batch = [row(i) for i in range(1, 201)]
    with pytest.raises(page.WaError):
        read({'a': {0: batch, 200: batch}}, limit=500)

def test_inclusive_boundary_with_changed_body_is_rejected():
    with pytest.raises(page.WaError):
        read({'a': {0: [row(i) for i in range(1, 201)],
                    200: [row(200, content='changed'), row(201)]}}, limit=500)

def test_same_identity_changed_within_page_is_rejected():
    with pytest.raises(page.WaError):
        read({'a': {0: [row(1), row(1, content='changed')]}})

def test_later_session_low_seq_precedes_earlier_session_high_seq():
    result = read({'a': {0: [row(100), row(101)]}, 'b': {0: [row(1, 'b')]}}, limit=2)
    assert [(r['seq'], r['talker']) for r in result] == [(1, 'b'), (100, 'a')]

def test_same_sequence_first_group_over_limit_refuses_without_partial_cursor():
    with pytest.raises(page.WaError) as caught:
        read({'a': {0: [row(1)]}, 'b': {0: [row(1, 'b')]}}, limit=1)
    assert caught.value.reason == 'wechat_sequence_group_too_large'

def test_oversized_same_sequence_group_is_not_cut_by_byte_budget():
    large = 'x' * (page.PAGE_BYTES // 2)
    with pytest.raises(page.WaError) as caught:
        read({'a': {0: [row(1, content=large)]},
              'b': {0: [row(1, 'b', large)]}}, limit=500)
    assert caught.value.reason == 'wechat_sequence_group_too_large'

def test_history_budget_exhaustion_does_not_return_partial_prefix(monkeypatch):
    monkeypatch.setattr(page, 'MAX_SCANNED_ROWS', 400)
    pages = {'a': {0: [row(i) for i in range(1, 201)],
                   200: [row(i) for i in range(201, 401)]}}
    with pytest.raises(page.WaError) as caught:
        read(pages, limit=500)
    assert caught.value.reason == 'wechat_read_history_limit'

def test_time_budget_returns_no_partial_cursor_and_resume_keeps_boundary(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(page.time, 'monotonic', lambda: now[0])
    pages = {'a': {0: [row(i) for i in range(1, 201)], 200: [row(200), row(201)]}}
    base = fetcher(pages)
    def slow(path, query, **kwargs):
        now[0] += 1
        return base(path, query, **kwargs)
    reader = page.ResumableReads()
    with pytest.raises(page.WaError) as caught:
        reader.read(slow, time_range=WINDOW, talker='a', since_seq=0, limit=500, seconds=.5)
    assert caught.value.reason == 'wechat_read_catching_up'
    assert caught.value.retryable
    result = reader.read(base, time_range=WINDOW, talker='a', since_seq=0, limit=500)
    assert [r['seq'] for r in result] == list(range(1, 202))

def test_reset_during_fetch_invalidates_result():
    reader = page.ResumableReads()
    def fetch(path, query, **kwargs):
        reader.reset()
        return [row(1)]
    with pytest.raises(page.WaError) as caught:
        reader.read(fetch, time_range=WINDOW, talker='a', since_seq=0, limit=500)
    assert caught.value.reason == 'wechat_read_context_changed'

def test_page_drift_during_consistency_check_rejects_without_partial_result():
    calls = []
    pages = {'a': {0: [row(i) for i in range(1, 201)], 200: [row(200), row(201)]}}
    base = fetcher(pages)
    def changing(path, query, **kwargs):
        offset = query['offset']
        calls.append(offset)
        rows = [dict(item) for item in base(path, query, **kwargs)]
        if offset == 0 and calls.count(0) > 1:
            rows[0]['content'] = 'changed-during-scan'
        return rows
    with pytest.raises(page.WaError) as caught:
        page.collect_messages(changing, time_range=WINDOW, talker='a', since_seq=0, limit=500)
    assert caught.value.reason == 'wechat_read_pagination_unavailable'
    assert len(calls) <= 4, 'A drift rejection must not automatically restart the whole scan'

def test_consistency_reads_share_time_budget_and_resume_without_restart(monkeypatch):
    now, calls = [0.0], []
    monkeypatch.setattr(page.time, 'monotonic', lambda: now[0])
    pages = {'a': {0: [row(i) for i in range(1, 201)], 200: [row(200), row(201)]}}
    base = fetcher(pages)
    def slow(path, query, **kwargs):
        calls.append(query['offset'])
        now[0] += 1
        return base(path, query, **kwargs)
    reader = page.ResumableReads()
    with pytest.raises(page.WaError) as caught:
        reader.read(slow, time_range=WINDOW, talker='a', since_seq=0, limit=500, seconds=2.5)
    assert caught.value.reason == 'wechat_read_catching_up'
    assert calls == [0, 200, 0], 'Verification I/O must obey the original bounded deadline'
    result = reader.read(slow, time_range=WINDOW, talker='a', since_seq=0, limit=500, seconds=2)
    assert [r['seq'] for r in result] == list(range(1, 202))
    assert calls == [0, 200, 0, 200], 'Resume must not repeat finished verification reads'

def test_reset_during_consistency_check_cannot_publish_verified_prefix():
    reader, calls = page.ResumableReads(), []
    pages = {'a': {0: [row(i) for i in range(1, 201)], 200: [row(200), row(201)]}}
    base = fetcher(pages)
    def reset_on_check(path, query, **kwargs):
        calls.append(query['offset'])
        if calls.count(0) == 2:
            reader.reset()
        return base(path, query, **kwargs)
    with pytest.raises(page.WaError) as caught:
        reader.read(reset_on_check, time_range=WINDOW, talker='a', since_seq=0, limit=500)
    assert caught.value.reason == 'wechat_read_context_changed'
    assert len(calls) <= 4
