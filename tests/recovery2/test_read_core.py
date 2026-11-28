import pytest
import json
from pathlib import Path
from qtrade_winagent import wechat_read_page as page

WINDOW = '2026-11-18~2026-11-19'

def row(seq, talker='a', content='synthetic'):
    return {'seq': seq, 'talker': talker, 'content': content}

def fetcher(pages):
    def fetch(path, query, **kwargs):
        if path.endswith('/session'):
            return [{'userName': name} for name in pages]
        return pages[query['talker']].get(query['offset'], [])
    return fetch

def read(pages, limit=10):
    return page.collect_messages(fetcher(pages), time_range=WINDOW,
        talker=None, since_seq=0, limit=limit)

def test_nonmonotonic_page_rejected_without_returning_partial_cursor():
    with pytest.raises(page.WaError):
        read({'a': {0: [row(3), row(1), row(2)]}})

def test_cross_page_regression_rejected_without_returning_early_prefix():
    pages = {'a': {0: [row(i) for i in range(101, 301)],
                   200: [row(300), row(1), row(301)]}}
    with pytest.raises(page.WaError):
        read(pages, limit=2)

def test_same_sequence_across_sessions_is_never_cut_in_half():
    pages = {'a': {0: [row(1), row(2)]}, 'b': {0: [row(2, 'b')]}}
    assert [(r['seq'], r['talker']) for r in read(pages, limit=2)] == [(1, 'a')]

def test_short_overlapping_tail_is_legal():
    pages = {'a': {0: [row(i) for i in range(1, 201)], 200: [row(200), row(201)]}}
    result = read(pages, limit=500)
    assert [r['seq'] for r in result] == list(range(1, 202))

def test_observed_inclusive_boundary_relative_fixture_is_lossless():
    arrays = json.loads(Path(__file__).with_name('chatlog-relative-pages.json').read_text())['relative_sequence_pages']
    assert len(arrays[0]) == 200 and arrays[0][-1] == arrays[1][0]
    assert set(arrays[0]) & set(arrays[1]) == {arrays[0][-1]}
    # No real sender, text, native identity or absolute sequence is retained.
    pages = {'a': {0: [row(i + 1) for i in arrays[0]],
                   200: [row(i + 1) for i in arrays[1]]}}
    assert [r['seq'] for r in read(pages, limit=500)] == [i + 1 for i in arrays[0] + arrays[1][1:]]
