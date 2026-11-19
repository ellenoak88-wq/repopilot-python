from eval.compare_fusion import HEAD, POOL, candidate_pools, window_rankings
from repopilot.hybrid import chunk_key, fuse


def test_reserved_heads_survive_competition_and_overlap():
    def chunk(n):
        return dict(path=f'{n:04}.go', start=1, end=2, text='', score=1)
    lexical = [chunk(i) for i in range(POOL)]
    dense = [chunk(i) for i in range(POOL, 2 * POOL - 10)] + lexical[:10]
    pools = candidate_pools(lexical, dense)
    assert pools['vector'] == dense
    assert pools['current'] == fuse(lexical, dense, POOL)
    keys = lambda seq: {chunk_key(c) for c in seq}
    heads = keys(lexical[:HEAD] + dense[:HEAD])
    assert heads - keys(pools['weighted'])
    assert heads <= keys(pools['reserved'])
    assert len(keys(pools['reserved'])) == len(pools['reserved']) == POOL
    assert [c['score'] for c in pools['reserved']] == sorted((c['score'] for c in pools['reserved']), reverse=True)
    small = candidate_pools(lexical[:3], lexical[1:5])
    assert len(small['reserved']) == 5


def test_window_boundary_excludes_51_but_can_promote_50():
    chunks = [dict(path=f'file_{i}.go', start=1, end=1, score=1, text='') for i in range(1, 53)]
    chunks[49]['path'] = 'near.go'
    chunks[50]['path'] = 'far.go'
    result = window_rankings('`near.go` `far.go`', chunks)
    keys = lambda cs: [chunk_key(c) for c in cs]
    assert keys(result['unranked']) == keys(chunks[:50])
    assert chunks[49]['path'] in [c['path'] for c in result['rerank50'][:5]]
    assert keys(result['rerank50']) != keys(chunks[:50])
    assert sorted(keys(result['rerank50'])) == sorted(keys(chunks[:50]))
    assert chunk_key(chunks[50]) in keys(result['rerank150'][:5])
    assert window_rankings('', []) == {'unranked': [], 'rerank150': [], 'rerank50': []}
