#!/usr/bin/env python3
"""Free, deterministic retrieval and router evaluation over the v2 datasets.

No LLM and no balance. Each message (alias included, as the reply graph sees it) is
embedded through the real sidecar model and searched in the real build-time index.

Per item it measures:
* router: does ``retrieval.route`` decide to search, against the item's label;
* store ranking: hit@1, hit@3 and reciprocal rank of the raw top-3 (labelled items);
* end to end: what the model would actually receive = router decision + the
  ``KnowledgeRetriever`` threshold (min_score) + top_k. For kb items that is the
  "e2e hit@3"; for everything else, any chunk passed is context the model did not need.

Results are split by author (claude vs human) and category, written to
evals/results/retrieval_v2.json and printed as Markdown tables.
Run it with evals/run-retrieval-eval.sh (embedder sidecar + pgvector + bots image).
"""
import asyncio
import collections
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'containers/bots'))
sys.path.insert(0, str(ROOT / 'evals'))

import eval_cases  # noqa: E402
from bots import knowledge, text  # noqa: E402
from bots.embeddings import SidecarEmbeddings  # noqa: E402
from bots.retrieval import ROUTE_KNOWLEDGE, KnowledgeRetriever, route, vocabulary_from  # noqa: E402
from bots.vectorstore import IndexVectorStore, PgVectorStore  # noqa: E402

K = 3


def percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))] if ordered else None


# Ablation, off by default (production embeds the line as said, alias included).
STRIP_ALIAS = os.environ.get('EVAL_STRIP_ALIAS') == '1'


def query_of(item):
    if not STRIP_ALIAS:
        return item['question']
    bot = eval_cases.BOTS[item['bot']]
    return text.strip_mention(item['question'], [bot['nickname'], bot['username']] + bot['aliases'] + [item['bot']])


async def score_item(item, store, retriever, vocabulary):
    routed = route(item['question'], vocabulary) == ROUTE_KNOWLEDGE
    started = time.perf_counter()
    scored = await store.asimilarity_search_with_score(query_of(item)[:300], k=K)
    latency = (time.perf_counter() - started) * 1000
    top = [(doc.metadata['section'], round(score, 3)) for doc, score in scored]
    passed = [(s, sc) for s, sc in top if sc >= retriever.min_score] if routed else []
    labelled = bool(item.get('sections'))
    rank = next((i + 1 for i, (s, _) in enumerate(top) if s in item['sections']), None) if labelled else None
    return {
        'id': item['id'], 'author': item['author'], 'category': item['category'], 'bot': item['bot'],
        'question': item['question'], 'router_label': item['router'], 'routed': routed,
        'labelled': labelled, 'rank': rank, 'top': top, 'passed': passed,
        'e2e_hit': labelled and any(s in item['sections'] for s, _ in passed),
        'latency_ms': round(latency, 2), 'tags': item['tags'],
    }


def summarize(rows):
    out = {'n': len(rows)}
    labelled = [r for r in rows if r['labelled']]
    if labelled:
        out['labelled'] = len(labelled)
        out['hit@1'] = round(sum(r['rank'] == 1 for r in labelled) / len(labelled), 3)
        out['hit@3'] = round(sum(r['rank'] is not None for r in labelled) / len(labelled), 3)
        out['mrr'] = round(statistics.mean(1 / r['rank'] if r['rank'] else 0 for r in labelled), 3)
        out['e2e_hit@3'] = round(sum(r['e2e_hit'] for r in labelled) / len(labelled), 3)
    judged = [r for r in rows if r['router_label'] != 'any']
    if judged:
        out['router_accuracy'] = round(sum(r['routed'] == (r['router_label'] == 'retrieve') for r in judged) / len(judged), 3)
    out['routed_rate'] = round(sum(r['routed'] for r in rows) / len(rows), 3)
    out['context_passed_rate'] = round(sum(bool(r['passed']) for r in rows) / len(rows), 3)
    out['best_score_max'] = max((r['top'][0][1] for r in rows if r['top']), default=None)
    return out


def router_confusion(rows):
    judged = [r for r in rows if r['router_label'] != 'any']
    tp = sum(r['routed'] and r['router_label'] == 'retrieve' for r in judged)
    fp = sum(r['routed'] and r['router_label'] == 'chat' for r in judged)
    fn = sum(not r['routed'] and r['router_label'] == 'retrieve' for r in judged)
    tn = sum(not r['routed'] and r['router_label'] == 'chat' for r in judged)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    return {'n': len(judged), 'tp': tp, 'fp': fp, 'fn': fn, 'tn': tn,
            'precision': round(precision, 3) if precision is not None else None,
            'recall': round(recall, 3) if recall is not None else None,
            'accuracy': round((tp + tn) / len(judged), 3) if judged else None}


def table(title, groups):
    cols = ['n', 'labelled', 'hit@1', 'hit@3', 'mrr', 'e2e_hit@3', 'router_accuracy', 'routed_rate',
            'context_passed_rate', 'best_score_max']
    lines = [f'\n### {title}\n', '| group | ' + ' | '.join(cols) + ' |', '|' + '---|' * (len(cols) + 1)]
    for name, summary in groups.items():
        lines.append(f'| {name} | ' + ' | '.join('' if summary.get(c) is None else str(summary.get(c)) for c in cols) + ' |')
    return '\n'.join(lines)


async def main():
    index = knowledge.load_index(os.environ.get('BOTS_RAG_INDEX', '/app/knowledge/kb_index.json'))
    sections = {chunk['section'] for chunk in index['chunks']}
    items = eval_cases.load_all(sections)
    embedding = SidecarEmbeddings(os.environ.get('BOTS_RAG_EMBEDDER_URL', 'http://127.0.0.1:9104'),
                                  index['model_sha256'], index['dim'], timeout=5)
    await embedding.aembed_query('calentamiento')
    vocabulary = vocabulary_from(index)
    memory = IndexVectorStore(index, embedding)
    retriever = KnowledgeRetriever(memory, vocabulary=vocabulary)  # production defaults: top_k 3, min_score 0.35
    rows = [await score_item(item, memory, retriever, vocabulary) for item in items]

    report = {'strip_alias': STRIP_ALIAS, 'k': K, 'min_score': retriever.min_score, 'top_k': retriever.top_k, 'groups': {}, 'router': {}}
    for author in eval_cases.DATASETS:
        mine = [r for r in rows if r['author'] == author]
        if not mine:
            report['groups'][author] = {'n': 0}
            continue
        groups = collections.OrderedDict()
        for category in eval_cases.CATEGORIES:
            subset = [r for r in mine if r['category'] == category]
            if subset:
                groups[category] = summarize(subset)
        groups['all'] = summarize(mine)
        report['groups'][author] = groups
        report['router'][author] = router_confusion(mine)
        print(table(f'author={author}', groups))
        print(f'\nrouter ({author}): {report["router"][author]}')
    latencies = [r['latency_ms'] for r in rows]
    report['latency_ms'] = {'p50': percentile(latencies, .5), 'p95': percentile(latencies, .95)}

    dsn = os.environ.get('BOTS_RAG_DSN')
    if dsn:
        store = PgVectorStore(dsn, embedding, index['dim'])
        await store.ensure_schema()
        await store.sync_index(index)
        pg_rows = [await score_item(item, store, retriever, vocabulary) for item in items]
        await store.close()
        mismatches = [r['id'] for r, p in zip(rows, pg_rows) if [s for s, _ in r['top']] != [s for s, _ in p['top']]]
        report['pgvector_top3_mismatches'] = mismatches
        print(f'\npgvector vs memory: {len(mismatches)} items with a different top-3 {mismatches}')

    print('\nworst kb items (rank != 1 or not passed end to end):')
    for r in rows:
        if r['category'] == 'kb' and r['labelled'] and (r['rank'] != 1 or not r['e2e_hit']):
            print(f'  {r["author"]}:{r["id"]} rank={r["rank"]} routed={r["routed"]} q={r["question"]!r} top={r["top"]}')
    print('\nnon-kb items that passed context to the model:')
    for r in rows:
        if r['category'] != 'kb' and r['passed']:
            print(f'  {r["author"]}:{r["id"]} [{r["category"]}] q={r["question"]!r} passed={r["passed"]}')
    print('\nrouter errors:')
    for r in rows:
        if r['router_label'] != 'any' and r['routed'] != (r['router_label'] == 'retrieve'):
            print(f'  {r["author"]}:{r["id"]} label={r["router_label"]} routed={r["routed"]} q={r["question"]!r}')
    report['items'] = rows
    out = Path(os.environ.get('EVAL_RESULTS_DIR', '/tmp')) / ('retrieval_v2_strip_alias.json' if STRIP_ALIAS else 'retrieval_v2.json')
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(f'\nwrote {out}')


if __name__ == '__main__':
    asyncio.run(main())
