"""Paired compiler workload, not a model-token or whole-task benchmark.

Compare unchanged whole-page selection with opt-in query selection on identical
snapshots. Both routes must retain the constraint and supply the original answer.
"""

import json
from pathlib import Path
import statistics
import tempfile
import time

from contextrail import Compiler, Scope, Selection, Store, Target


def measure():
    output = []
    with tempfile.TemporaryDirectory() as directory, Store(Path(directory) / 'state.sqlite3') as store:
        for label, content, query, answer in (
            ('calculator.py', b'import math\n\ndef calculate(value):\n    return math.ceil(value)\n\n'
             + b'def unrelated():\n    return "' + b'x' * 18000 + b'"\n', 'calculate', 'return math.ceil(value)'),
            ('policy.md', '# 旧记录\n'.encode() + b'x' * 18000 + '\n# 退款\n退款金额上限为42元。\n'.encode(),
             '退款金额', '退款金额上限为42元。'),
        ):
            scope = Scope('tenant', 'project', 'branch', label)
            target = Target('session', 'provider', 'model')
            owner = store.create_task(scope, target, 'Answer from original source', constraints=('Never charge twice.',),
                                      allowed_providers=(target.provider,))
            rule = store.put(scope, owner, 'hard-rule', b'Never charge twice.', expected_revision=0)
            source = store.put(scope, owner, label, content, expected_revision=0)
            sid = store.snapshot(scope, owner, (Selection(rule, required=True), Selection(source)))
            compiler = Compiler(store)
            samples = {'whole_page': [], 'query': []}
            results = {}
            for iteration in range(30):
                for route in (('whole_page', 'query') if iteration % 2 == 0 else ('query', 'whole_page')):
                    started = time.perf_counter()
                    packet = compiler.compile(scope, sid, target.session, budget=50000,
                                              **({'query': query} if route == 'query' else {}))
                    samples[route].append((time.perf_counter() - started) * 1000)
                    text = '\n'.join(row['text'] for row in json.loads(packet.body)['evidence'])
                    if answer not in text or 'Never charge twice.' not in text:
                        raise AssertionError('The original answer or hard constraint was lost.')
                    tight = compiler.compile(scope, sid, target.session, budget=6000,
                                             **({'query': query} if route == 'query' else {}))
                    tight_text = '\n'.join(row['text'] for row in json.loads(tight.body)['evidence'])
                    results[route] = {'packet_bytes': packet.units, 'answer_and_constraint': True,
                                      '6000_byte_answer_available': answer in tight_text}
            for route, timings in samples.items():
                results[route].update(median_ms=statistics.median(timings), p95_ms=sorted(timings)[28])
            output.append({'scenario': label, 'source_bytes': len(content), 'iterations_each': 30, **results})
    return {'boundary': 'local compiler only; provider tokens and whole-task latency unknown', 'results': output}


if __name__ == '__main__':
    print(json.dumps(measure(), ensure_ascii=False, indent=2))
