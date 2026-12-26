"""Bounded literal provenance, adapted from ai-memory keep_tokens.rs (MIT).

Upstream 1bd866375b01031d63db54862a133376598d3701; see notices.
No language entailment claim: gates check declared requirements and literal facts.
"""
import re

POLICY='contextrail.literal-fidelity.v1'
PATTERNS=(
    ('url',r'https?://[^\s<>()\[\]"\'`，。；]+'),
    ('path',r'[A-Za-z]:[\\/][^\s<>"\'`，。；]+|(?:[\w.\-]{1,128}/){1,16}[\w.\-]{1,128}\.[A-Za-z0-9]{1,16}'),
    ('command',r'`([^`\n]{1,1024})`'),
    ('error',r'(?<![\w])(?:E\d{2,6}|ERR_[A-Z0-9_]+|HTTP\s?\d{3}|0x[0-9a-fA-F]{4,16})(?![\w])'),
    ('version',r'(?<![\w.])v?\d+\.\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.\-]+)?(?![\w.])'),
    ('quantity',r'(?<![\w.])\d+(?:\.\d+)?\s*(?:ms|s|sec|min|MiB|GiB|KiB|MB|GB|KB|bytes|tokens|%|毫秒|秒|分钟|小时|字节|次|条)(?![A-Za-z])'),
    ('negation',r'(?:不要|禁止|不得|不能|不允许|勿|\bdo not\b|\bmust not\b|\bnever\b|\bnot allowed\b)[^\n。；;!?！？]{1,512}'),
)
COMPILED=[(k,re.compile(p,re.I if k=='negation' else 0)) for k,p in PATTERNS]


def residue(sources,*,max_source_bytes=262144,max_entries=256):
    entries=[];scanned=total=omitted=0;seen=set();source_rows=[]
    for source in sources:
        text=source['text'];raw=text.encode('utf-8');total+=len(raw)
        prefix=raw[:max_source_bytes].decode('utf-8','ignore');used=len(prefix.encode());scanned+=used
        source_rows.append({'source':source['source'],'total_bytes':len(raw),'scanned_bytes':used})
        for kind,pattern in COMPILED:
            for m in pattern.finditer(prefix):
                a,b=m.span(1 if kind=='command' else 0);literal=prefix[a:b].rstrip('.,;:，。；：')
                b=a+len(literal)
                if not literal:continue
                key=(str(source['source']),kind,a,b)
                if key in seen:continue
                seen.add(key)
                if len(entries)>=max_entries or len(literal)>1024:omitted+=1;continue
                lo=max(prefix.rfind('\n',0,a),prefix.rfind('。',0,a),prefix.rfind('；',0,a))+1
                ends=[p for p in (prefix.find('\n',b),prefix.find('。',b),prefix.find('；',b)) if p>=0]
                hi=min(ends) if ends else len(prefix)
                lo=max(lo,a-192);hi=min(hi,b+192)
                entries.append({'kind':kind,'text':literal,'source':source['source'],
                    'start':source.get('start',0)+len(prefix[:a].encode()),'end':source.get('start',0)+len(prefix[:b].encode()),
                    'context':prefix[lo:hi],'context_start':source.get('start',0)+len(prefix[:lo].encode()),
                    'context_end':source.get('start',0)+len(prefix[:hi].encode()),'range_unit':'source_utf8_bytes'})
    return {'schema':POLICY,'entries':entries,'sources':source_rows,'coverage':'bounded_literal_rules_not_semantic_entailment',
            'loss':{'total_source_bytes':total,'scanned_bytes':scanned,'unscanned_bytes':total-scanned,'omitted_entries':omitted,
                    'selected_entries':len(entries),'complete_within_rules':scanned==total and not omitted}}


def validate(text,sources,*,required=(),require_coverage=True,claims=None):
    if not isinstance(text,str) or not text.strip():raise ValueError('A nonempty derivation is required')
    mined=residue(sources);out=residue([{'source':'draft','text':text}]);problems=[]
    for item in required:
        if item.strip() and item.strip() not in text:problems.append({'kind':'missing_required','text':item})
    critical={'version','quantity'}
    values={(x['kind'],x['text']) for x in mined['entries'] if x['kind'] in critical}
    actual={(x['kind'],x['text']) for x in out['entries'] if x['kind'] in critical}
    if require_coverage:
        for k,value in sorted(values-actual):problems.append({'kind':'missing_literal','literal_kind':k,'text':value})
    for k,value in sorted(actual-values):problems.append({'kind':'unsupported_literal','literal_kind':k,'text':value})
    for entry in mined['entries']:
        if entry['kind']=='negation' and entry['text'] not in text:
            problems.append({'kind':'missing_negation','text':entry['text'],'source':entry['source']})
    if not mined['loss']['complete_within_rules'] or not out['loss']['complete_within_rules']:
        problems.append({'kind':'coverage_incomplete'})
    if claims is not None:
        if not isinstance(claims,list) or len(claims)>128:raise ValueError('Invalid claims')
        for claim in claims:
            if not isinstance(claim,dict) or claim.get('kind') not in {'source','inference','unknown'} or not isinstance(claim.get('text'),str):
                raise ValueError('Claims require source/inference/unknown kind and text')
            if claim['kind']=='source':
                quote=claim.get('quote');citation=claim.get('citation')
                if not isinstance(quote,str) or not quote or claim['text'] not in quote or not any(s['source']==citation and quote in s['text'] for s in sources):
                    problems.append({'kind':'unsupported_source_claim','text':claim['text']})
            elif claim.get('citation') is not None or claim.get('quote') is not None:
                problems.append({'kind':'non_source_claim_with_proof','text':claim['text']})
    return {'policy':POLICY,'accepted':not problems,'problems':problems,'residue':mined,
            'claim_scope':'declared_claim_kinds_and_literal_coverage; unrestricted_semantic_inference_unproven'}


# --- Spec E1 deterministic extraction & guard helpers (additive) ---
from decimal import Decimal, InvalidOperation
import unicodedata

_DATE_RE = re.compile(r'\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)?\b')
_VERSION_E1_RE = re.compile(
    r'(?<![A-Za-z0-9_.])([vV]?\d+\.\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.\-]*[0-9A-Za-z])?)'
    r'(?![A-Za-z0-9_]|\.[0-9])'
)
_CURRENCY_PREFIX_RE = re.compile(
    r'(?<![A-Za-z0-9_])(\$|€|£|¥|￥)\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?![A-Za-z0-9_]|\.\d)'
)
_QUANTITY_E1_RE = re.compile(
    r'(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*'
    r'(milliseconds?|msecs?|ms|毫秒|seconds?|secs?|sec|s|秒|minutes?|mins?|min|分钟|hours?|hrs?|hr|小时|'
    r'KiB|MiB|GiB|KB|MB|GB|bytes?|字节|%|％|percent|USD|CNY|RMB|EUR|GBP|美元|人民币|元|'
    r'retries|retry|attempts?|times?|tokens?|days?|次|条|天)(?![A-Za-z])',
    re.I,
)
_ORDINAL_CONTEXT_RE = re.compile(
    r'(?:(?:step|phase|part|stage|section|chapter|item|turn|level|tier|v|r)\s*$|第\s*$)',
    re.I,
)
_BARE_NUMBER_RE = re.compile(
    r'(?<![A-Za-z0-9_./-])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?![A-Za-z0-9_/-]|\.\d)'
)

_EMAIL_RE = re.compile(r'(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w.-])')
_IBAN_RE = re.compile(r'(?<![A-Za-z0-9])[A-Z]{2}\d{2}[A-Z0-9]{8,28}(?![A-Za-z0-9])')
_URL_E1_RE = re.compile(r'https?://[^\s<>()\[\]"\'`，。；]+')
_WIN_PATH_RE = re.compile(r'[A-Za-z]:[\\/][^\s<>"\'`，。；]+')
_FILE_PATH_RE = re.compile(r'(?<![A-Za-z0-9:/._-])(?:[\w.\-]{1,128}/){1,16}[\w.\-]{1,128}\.[A-Za-z0-9]{1,16}(?![A-Za-z0-9/])')
_DIR_PATH_RE = re.compile(r'(?<![A-Za-z0-9:/._-])(?:[\w.\-]{1,128}/){1,16}(?=[\s"\'`),，。；之内外]|$)')
_ERROR_E1_RE = re.compile(r'(?<![\w])(?:E\d{2,6}|ERR_[A-Z0-9_]+|HTTP\s?\d{3}|0x[0-9a-fA-F]{4,16})(?![\w])')
_REQ_ID_RE = re.compile(r'(?<![A-Za-z0-9_])R\d{3,}(?![A-Za-z0-9_])')

_TIME_TO_MS = {
    'ms': Decimal('1'), 'msec': Decimal('1'), 'msecs': Decimal('1'),
    'millisecond': Decimal('1'), 'milliseconds': Decimal('1'), '毫秒': Decimal('1'),
    's': Decimal('1000'), 'sec': Decimal('1000'), 'secs': Decimal('1000'),
    'second': Decimal('1000'), 'seconds': Decimal('1000'), '秒': Decimal('1000'),
    'min': Decimal('60000'), 'mins': Decimal('60000'),
    'minute': Decimal('60000'), 'minutes': Decimal('60000'), '分钟': Decimal('60000'),
    'hr': Decimal('3600000'), 'hrs': Decimal('3600000'),
    'hour': Decimal('3600000'), 'hours': Decimal('3600000'), '小时': Decimal('3600000'),
}
_SIZE_TO_BYTES = {
    'byte': Decimal('1'), 'bytes': Decimal('1'), '字节': Decimal('1'),
    'kb': Decimal('1000'), 'mb': Decimal('1000000'), 'gb': Decimal('1000000000'),
    'kib': Decimal('1024'), 'mib': Decimal('1048576'), 'gib': Decimal('1073741824'),
}
_CURRENCY_NORM = {
    '$': 'currency:usd', 'usd': 'currency:usd', '美元': 'currency:usd',
    '¥': 'currency:cny', '￥': 'currency:cny', 'cny': 'currency:cny',
    'rmb': 'currency:cny', '元': 'currency:cny', '人民币': 'currency:cny',
    '€': 'currency:eur', 'eur': 'currency:eur',
    '£': 'currency:gbp', 'gbp': 'currency:gbp',
}
_COUNT_UNITS = frozenset({'retry', 'retries', 'attempt', 'attempts', 'time', 'times', '次', '条'})

_NEG_CUE_EN_RE = re.compile(
    r'\b(?:do\s+not|don\'t|does\s+not|doesn\'t|must\s+not|mustn\'t|should\s+not|shouldn\'t|'
    r'cannot|can\'t|will\s+not|won\'t|never|forbid(?:den|s)?|prohibit(?:ed|s)?|disallow(?:ed|s)?|'
    r'ban(?:ned)?|without|avoid(?:ing|s)?|refrain(?:\s+from)?|prevent(?:ing|s)?|block(?:ing|s)?|'
    r'instead\s+of|rather\s+than|not\s+allowed(?:\s+to)?|not\s+to|'
    r'no\s+(?:direct|silent|unapproved|manual|external|extra))\b',
    re.I,
)
_NEG_CUE_ZH_RE = re.compile(
    r'(?:严禁|禁止|不得|不要|不能|不允许|切勿|切忌|绝不|决不|不可|不准|避免|杜绝|阻止|拒绝|以免|免得|而不是|而非|勿|'
    r'不静默|不修改|不改动|不删除|不推送|不覆盖|不碰|不跳过|不忽略|不变更|不记录|不输出|不写入)'
)
_PROTECTIVE_CUE_RE = re.compile(
    r'(?:\b(?:unchanged|untouched|intact)\b|保持原样|保持不变|原封不动)',
    re.I,
)
_SKIP_CUE_EN_RE = re.compile(
    r'\b(?:skip(?:ping|ped|s)?|omit(?:ting|ted|s)?|bypass(?:ing|ed|s)?|ignore(?:d|s)?|ignoring|drop(?:ping|ped|s)?)\b',
    re.I,
)
_SKIP_CUE_ZH_RE = re.compile(r'(?:跳过|忽略|省略|绕过|丢弃|放弃)')
_OUTSIDE_QUAL_RE = re.compile(r'(?:\b(?:outside|beyond|external\s+to)\b|之外|以外|目录外|外部)', re.I)
_INSIDE_RESTRICTIVE_RE = re.compile(r'(?:\b(?:only|solely|exclusively|within)\b|(?:仅|只|仅限|只允许)[^，。；;]{0,16}(?:内|中|下))', re.I)

_EN_STOP = frozenset({
    'a', 'an', 'the', 'to', 'of', 'in', 'on', 'at', 'by', 'for', 'from', 'with', 'into', 'onto',
    'and', 'or', 'but', 'as', 'is', 'are', 'be', 'been', 'being', 'will', 'shall', 'would', 'should',
    'can', 'could', 'may', 'might', 'must', 'i', 'we', 'you', 'they', 'it', 'this', 'that', 'these',
    'those', 'all', 'any', 'our', 'your', 'their', 'my', 'fix', 'patch', 'right', 'away', 'now',
    'after', 'before', 'during', 'while', 'when', 'if', 'then', 'also', 'still', 'just', 'very',
    'already', 'about', 'there', 'here', 'directly', 'branch', 'full', 'suite', 'files', 'file',
})
_ZH_STOP_BIGRAMS = frozenset({
    '我们', '你们', '他们', '可以', '将会', '进行', '这个', '那个', '所有', '任何', '相关', '已经',
    '直接', '同时', '并且', '以及', '然后', '继续', '保持', '并将', '把超', '设为', '配置', '设置',
})
_EN_SYNONYM_MAP = {
    'delet': 'delete', 'remov': 'delete', 'erasing': 'delete', 'eras': 'delete',
    'modif': 'modify', 'edit': 'modify', 'chang': 'modify', 'alter': 'modify', 'updat': 'modify', 'touch': 'modify',
    'push': 'push', 'commit': 'commit', 'subm': 'submit', 'merg': 'merge',
    'run': 'run', 'execut': 'run', 'verif': 'verify',
    'expos': 'expose', 'leak': 'expose', 'log': 'log', 'print': 'log', 'writ': 'write',
    'backup': 'backup', 'test': 'test', 'unit': 'unit', 'main': 'main', 'api': 'api',
    'public': 'public', 'secret': 'secret', 'password': 'secret', 'key': 'secret',
    'skip': 'skip', 'omit': 'skip', 'bypass': 'skip', 'ignor': 'skip', 'drop': 'drop',
}
_ZH_SYNONYM_MAP = {
    '改动': '修改', '更改': '修改', '变更': '修改', '更新': '修改',
    '移除': '删除', '清除': '删除', '删掉': '删除',
    '丢弃': '丢弃', '扔掉': '丢弃',
    '目录外': '之外', '以外': '之外', '外部': '之外',
    '密钥': '密码', '口令': '密码',
    '输出': '记录', '写入': '记录', '打印': '记录',
    '执行': '运行',
}


def _norm_decimal(raw_int: str, raw_frac: str | None = None) -> Decimal:
    text = raw_int.replace(',', '') + ('.' + raw_frac if raw_frac is not None else '')
    val = Decimal(text)
    return val.normalize() if val != 0 else Decimal('0')


def _fmt_decimal(val: Decimal) -> str:
    s = format(val, 'f')
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return s or '0'


def extract_versions(text: str) -> list[dict]:
    """Extract normalized version literals (stripping optional leading 'v')."""
    if not text:
        return []
    out = []
    seen = set()
    # Mask URLs and dates so date/URL components don't falsely register as versions
    masked = _DATE_RE.sub(lambda m: ' ' * len(m.group(0)), text)
    masked = _URL_E1_RE.sub(lambda m: ' ' * len(m.group(0)), masked)
    for m in _VERSION_E1_RE.finditer(masked):
        raw = m.group(1)
        # Skip plain decimals like 0.5 or 1200.00 that have a quantity unit or currency attached
        after = text[m.end():m.end() + 12]
        before = text[max(0, m.start() - 3):m.start()]
        if not raw[0].lower() == 'v' and raw.count('.') == 1:
            if re.match(r'\s*(?:ms|s|sec|min|hr|KB|MB|GB|KiB|MiB|GiB|%|％|USD|CNY|RMB|EUR|GBP|毫秒|秒|分钟|小时|美元|元)\b', after, re.I):
                continue
            if any(sym in before for sym in ('$', '€', '£', '¥', '￥')):
                continue
            # Single-dot numbers without 'v' prefix and with 2 decimal digits like 1200.00 are numeric, not versions
            if len(raw.split('.')[0]) >= 3 or raw.endswith('.00'):
                continue
        norm = raw.lstrip('vV')
        key = (norm, m.start())
        if key not in seen:
            seen.add(key)
            out.append({'raw': raw, 'normalized': norm, 'start': m.start(), 'end': m.end()})
    return out


def extract_quantities(text: str) -> list[dict]:
    """Extract normalized numeric quantities, currencies, percentages, and bare numbers."""
    if not text:
        return []
    normalized_text = unicodedata.normalize('NFKC', text)
    # Build masked copy excluding dates, URLs, emails, IBANs, error codes, req IDs, versions, paths
    spans_to_mask: list[tuple[int, int]] = []
    for pat in (_DATE_RE, _URL_E1_RE, _EMAIL_RE, _IBAN_RE, _WIN_PATH_RE, _FILE_PATH_RE, _ERROR_E1_RE, _REQ_ID_RE):
        for m in pat.finditer(normalized_text):
            spans_to_mask.append(m.span())
    for v in extract_versions(normalized_text):
        spans_to_mask.append((v['start'], v['end']))

    chars = list(normalized_text)
    for a, b in spans_to_mask:
        for idx in range(a, min(b, len(chars))):
            chars[idx] = ' '
    masked = ''.join(chars)

    results: list[dict] = []
    used_spans: list[tuple[int, int]] = []

    def overlaps(a: int, b: int) -> bool:
        return any(not (b <= ua or a >= ub) for ua, ub in used_spans)

    # 1. Currency prefix ($1,000 / ¥500)
    for m in _CURRENCY_PREFIX_RE.finditer(masked):
        a, b = m.span()
        if overlaps(a, b):
            continue
        sym = m.group(1)
        try:
            val = _norm_decimal(m.group(2), m.group(3))
        except InvalidOperation:
            continue
        dim = _CURRENCY_NORM[sym]
        used_spans.append((a, b))
        results.append({'raw': m.group(0).strip(), 'dimension': dim, 'value': val, 'display': f'{_fmt_decimal(val)} ({dim})', 'start': a, 'end': b})

    # 2. Number + unit
    for m in _QUANTITY_E1_RE.finditer(masked):
        a, b = m.span()
        if overlaps(a, b):
            continue
        unit_raw = m.group(3)
        unit_low = unit_raw.lower()
        try:
            val = _norm_decimal(m.group(1), m.group(2))
        except InvalidOperation:
            continue
        if unit_low in _TIME_TO_MS:
            dim = 'time'
            val = (val * _TIME_TO_MS[unit_low]).normalize()
        elif unit_low in _SIZE_TO_BYTES:
            dim = 'size'
            val = (val * _SIZE_TO_BYTES[unit_low]).normalize()
        elif unit_low in _CURRENCY_NORM:
            dim = _CURRENCY_NORM[unit_low]
        elif unit_low in {'%', '％', 'percent'}:
            dim = 'pct'
        elif unit_low in _COUNT_UNITS:
            dim = 'count'
        elif unit_low in {'token', 'tokens'}:
            dim = 'tokens'
        elif unit_low in {'day', 'days', '天'}:
            dim = 'days'
        else:
            dim = f'unit:{unit_low}'
        if val == 0:
            val = Decimal('0')
        used_spans.append((a, b))
        results.append({'raw': m.group(0).strip(), 'dimension': dim, 'value': val, 'display': f'{_fmt_decimal(val)} ({dim})', 'start': a, 'end': b})

    # 3. Bare numbers (excluding ordinals/list markers like "1. " or "step 1")
    for m in _BARE_NUMBER_RE.finditer(masked):
        a, b = m.span()
        if overlaps(a, b):
            continue
        before = normalized_text[max(0, a - 16):a]
        after = normalized_text[b:b + 4]
        if _ORDINAL_CONTEXT_RE.search(before):
            continue
        # Skip numbered list markers at start of line/sentence like "1. " or "2) "
        if (a == 0 or normalized_text[a - 1] in '\n\r') and re.match(r'^[.)]\s', after):
            continue
        # Skip Chinese ordinal suffix like 第1步 / 1步
        if re.match(r'^[步项条章节个]', after) and '第' in before[-3:]:
            continue
        raw_num = m.group(1)
        try:
            if '.' in raw_num:
                ip, fp = raw_num.split('.', 1)
                val = _norm_decimal(ip, fp)
            else:
                val = _norm_decimal(raw_num, None)
        except InvalidOperation:
            continue
        used_spans.append((a, b))
        results.append({'raw': raw_num, 'dimension': 'bare', 'value': val, 'display': f'{_fmt_decimal(val)} (bare)', 'start': a, 'end': b})

    return results


def extract_entities(text: str) -> dict[str, set[str]]:
    """Extract normalized critical identifiers (urls, emails, ibans, paths, errors, req_ids)."""
    entities: dict[str, set[str]] = {
        'url': set(),
        'email': set(),
        'iban': set(),
        'path': set(),
        'error': set(),
        'req_id': set(),
    }
    if not text:
        return entities
    for m in _URL_E1_RE.finditer(text):
        entities['url'].add(m.group(0).rstrip('.,;:，。；：)'))
    # Remove URLs before extracting paths/emails so URL fragments aren't double-counted as paths
    no_url = _URL_E1_RE.sub(lambda m: ' ' * len(m.group(0)), text)
    for m in _EMAIL_RE.finditer(no_url):
        entities['email'].add(m.group(0).lower())
    no_email = _EMAIL_RE.sub(lambda m: ' ' * len(m.group(0)), no_url)
    for m in _IBAN_RE.finditer(no_email):
        entities['iban'].add(m.group(0).upper())
    for m in _WIN_PATH_RE.finditer(no_email):
        p = m.group(0).rstrip('.,;:，。；：)').replace('\\', '/')
        entities['path'].add(p)
    no_win = _WIN_PATH_RE.sub(lambda m: ' ' * len(m.group(0)), no_email)
    for m in _FILE_PATH_RE.finditer(no_win):
        p = m.group(0).rstrip('.,;:，。；：)').lstrip('./')
        if p:
            entities['path'].add(p)
    for m in _DIR_PATH_RE.finditer(no_win):
        p = m.group(0).lstrip('./')
        if p and not any(existing.startswith(p) and existing != p for existing in entities['path']):
            entities['path'].add(p)
    for m in _ERROR_E1_RE.finditer(no_email):
        entities['error'].add(re.sub(r'\s+', ' ', m.group(0).upper()))
    for m in _REQ_ID_RE.finditer(no_email):
        entities['req_id'].add(m.group(0).upper())
    return entities


def _stem_en(word: str) -> str:
    w = word.lower()
    if w in _EN_SYNONYM_MAP:
        return _EN_SYNONYM_MAP[w]
    for suffix in ('ing', 'ied', 'ed', 'es', 's', 'ly'):
        if len(w) > len(suffix) + 2 and w.endswith(suffix):
            cand = w[:-len(suffix)]
            if cand in _EN_SYNONYM_MAP:
                return _EN_SYNONYM_MAP[cand]
            if suffix == 'ied':
                cand = cand + 'y'
                if cand in _EN_SYNONYM_MAP:
                    return _EN_SYNONYM_MAP[cand]
            w = cand
            break
    for prefix, canonical in _EN_SYNONYM_MAP.items():
        if len(prefix) >= 4 and w.startswith(prefix):
            return canonical
    return w


def _polarity_tokens(text: str) -> set[str]:
    """Extract normalized EN/ZH semantic content tokens for polarity comparison."""
    toks: set[str] = set()
    low = unicodedata.normalize('NFKC', text).lower()
    # Preserve literal directory/file paths as strong tokens
    for p in extract_entities(text)['path']:
        toks.add('path:' + p.lower().rstrip('/'))
    # English words
    for word in re.findall(r'[a-z][a-z0-9_-]{1,}', low):
        if word in _EN_STOP:
            continue
        stemmed = _stem_en(word)
        if stemmed not in _EN_STOP and len(stemmed) >= 2:
            toks.add('en:' + stemmed)
    # Chinese runs: normalize known synonyms first, then extract bigrams & key single verbs
    zh_text = low
    for src, dst in _ZH_SYNONYM_MAP.items():
        zh_text = zh_text.replace(src, dst)
    for run in re.findall(r'[\u3400-\u9fff]+', zh_text):
        # Strip negation prefixes from the run when extracting target predicate tokens
        cleaned = _NEG_CUE_ZH_RE.sub('', run)
        cleaned = re.sub(r'^[的是在了将把并及和与对向于从以按只仅]+|[的是在了将把并及和与对向于从以按只仅]+$', '', cleaned)
        if len(cleaned) == 1 and cleaned in {'改', '删', '推', '丢', '跳', '写', '读', '测'}:
            toks.add('zh:' + cleaned)
        elif len(cleaned) >= 2:
            for i in range(len(cleaned) - 1):
                bg = cleaned[i:i + 2]
                if bg not in _ZH_STOP_BIGRAMS:
                    toks.add('zh:' + bg)
    return toks


def claim_anchors(text: str) -> set[str]:
    """Content stems and CJK bigrams for matching short coordinated clauses."""
    tokens = _polarity_tokens(text)
    if "只读" in text or re.search(r"\bread[- ]?only\b", text, re.I):
        tokens.add("readonly")
    return tokens


def _split_polarity_clauses(text: str) -> list[str]:
    parts = re.split(r'[\n。；;！？!?]+|(?<=\S)\.\s+|(?:，\s*(?:同时|并且|并|而且|但|但是|且)|,\s*(?:and\s+(?:do\s+not|never|must\s+not|keep|set|while)|but|however|while)\b)', text, flags=re.I)
    return [p.strip() for p in parts if p and p.strip()]


def _extract_negated_span(clause: str) -> tuple[bool, bool, str]:
    """Return (has_negation, has_skip, target_span) for a single clause."""
    neg_en = _NEG_CUE_EN_RE.search(clause)
    neg_zh = _NEG_CUE_ZH_RE.search(clause)
    prot = _PROTECTIVE_CUE_RE.search(clause)
    skip_en = _SKIP_CUE_EN_RE.search(clause)
    skip_zh = _SKIP_CUE_ZH_RE.search(clause)

    neg_match = None
    if neg_en and neg_zh:
        neg_match = neg_en if neg_en.start() <= neg_zh.start() else neg_zh
    else:
        neg_match = neg_en or neg_zh

    skip_match = None
    if skip_en and skip_zh:
        skip_match = skip_en if skip_en.start() <= skip_zh.start() else skip_zh
    else:
        skip_match = skip_en or skip_zh

    if neg_match is not None:
        # For inline Chinese "不静默丢要求" / "不修改...", keep the verb after "不"
        matched_text = neg_match.group(0)
        if matched_text.startswith('不') and len(matched_text) >= 2 and matched_text not in {'不得', '不要', '不能', '不允许', '不可', '不准'}:
            target = matched_text[1:] + clause[neg_match.end():]
        else:
            target = clause[neg_match.end():]
        if not target.strip():
            target = clause
        return True, bool(skip_match), target.strip()

    if prot is not None:
        return True, False, clause

    if skip_match is not None:
        target = clause[skip_match.end():].strip() or clause
        return False, True, target

    return False, False, clause


def detect_polarity_flips(requirement_text: str, receipt_text: str) -> list[dict]:
    """Deterministically detect EN/ZH negation drops and affirmative-to-skip flips."""
    req_clauses = _split_polarity_clauses(requirement_text)
    rec_clauses = _split_polarity_clauses(receipt_text)
    flips: list[dict] = []

    req_prohibitions: list[tuple[str, str, set[str], bool]] = []
    req_affirmatives: list[tuple[str, set[str]]] = []
    all_req_neg_tokens: set[str] = set()

    for rc in req_clauses:
        has_neg, has_skip, target = _extract_negated_span(rc)
        if has_neg:
            toks = _polarity_tokens(target)
            if toks:
                req_prohibitions.append((rc, target, toks, bool(_OUTSIDE_QUAL_RE.search(target))))
                all_req_neg_tokens.update(toks)
        elif not has_skip:
            toks = _polarity_tokens(rc)
            if len(toks) >= 2:
                req_affirmatives.append((rc, toks))

    # Case A: Requirement prohibits X, receipt affirms X without negation/protection
    for rc, target, p_toks, req_has_outside in req_prohibitions:
        for hc in rec_clauses:
            h_neg, h_skip, _ = _extract_negated_span(hc)
            if h_neg:
                continue
            # Restrictive inside-only paraphrase ("仅修改 tests/ 内") does not affirm "修改 tests/ 之外"
            if req_has_outside and not _OUTSIDE_QUAL_RE.search(hc):
                continue
            if req_has_outside and _INSIDE_RESTRICTIVE_RE.search(hc) and not _OUTSIDE_QUAL_RE.search(hc):
                continue
            h_toks = _polarity_tokens(hc)
            overlap = p_toks & h_toks
            min_needed = 1 if len(p_toks) == 1 else 2
            ratio = len(overlap) / max(1, len(p_toks))
            if len(overlap) >= min_needed and ratio >= 0.45:
                flips.append({
                    'direction': 'dropped_negation',
                    'expected': rc,
                    'observed': hc,
                    'overlap': sorted(overlap),
                })
                break

    # Case B: Requirement affirms action X, receipt negates or skips X
    for rc, r_toks in req_affirmatives:
        for hc in rec_clauses:
            h_neg, h_skip, h_target = _extract_negated_span(hc)
            if not (h_neg or h_skip):
                continue
            # Do not flag protective paraphrases like "keep X unchanged" as negating X
            if _PROTECTIVE_CUE_RE.search(hc) and not h_skip:
                continue
            # Do not flag when receipt is faithfully echoing a requirement prohibition
            h_toks = _polarity_tokens(h_target)
            if not h_toks:
                continue
            if all_req_neg_tokens and len(h_toks & all_req_neg_tokens) / len(h_toks) >= 0.5:
                continue
            overlap = r_toks & h_toks
            min_needed = 1 if len(h_toks) == 1 and len(r_toks) <= 2 else 2
            ratio = len(overlap) / max(1, min(len(h_toks), len(r_toks)))
            if len(overlap) >= min_needed and ratio >= 0.5:
                flips.append({
                    'direction': 'negated_requirement',
                    'expected': rc,
                    'observed': hc,
                    'overlap': sorted(overlap),
                })
                break

    return flips
