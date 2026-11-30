"""Execute independent business reports against one permission-bound snapshot.

Only validated source rows are reused, in a bounded cache that dies with this
request. Partial business answers stay separate; source failures discard the
entire bundle. No model receives the results to invent a combined conclusion.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import asdict
import json
import re
import sys
import time

from portal_tools.q8_data.active_catalog import ActiveCatalogReadError
from . import business_reports as reports
from .business_policy import PURCHASE_PLAN_POLICY_VERSION, validate_business_action
from .service import ChangxiangAIQueryError, ChangxiangAIQueryService, QueryAnswer, _cutoff_label, _detail_rows
from .source_integrity import SourceIntegrityError

MAX_BUNDLE_ITEMS = 6
MAX_BUNDLE_SECONDS = 120
MAX_REQUEST_CACHE_BYTES = 64 * 1024 * 1024
MAX_BUNDLE_BYTES = 480 * 1024
_TABLES = ('PurchasePlans', 'SalesOrders')
_CHILDREN = {'PurchasePlans': 'PurchasePlansLine', 'SalesOrders': 'SalesOrdersline'}


def _fail(message, code='agent_contract_mismatch'):
    raise ChangxiangAIQueryError(message, code=code)


def _permission(reader):
    return (getattr(reader, 'policy_fingerprint', None), getattr(reader, 'administrator', None))


def _catalog(reader):
    catalog = tuple(reader.catalog())
    modules = tuple(m for table in _TABLES for m in catalog if m.table_name == table)
    if len(modules) != 2 or tuple(m.table_name for m in modules) != _TABLES:
        _fail('复合查询需要唯一、完整的采购计划及销售合同来源。', 'source_unavailable')
    return modules


def _bounded_size(value, limit):
    """Count actual Python containers, stopping once a value cannot be cached."""
    stack, seen, total = [value], set(), 0
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        total += sys.getsizeof(current)
        if total > limit:
            return total
        if isinstance(current, Mapping):
            stack.extend(current.keys()); stack.extend(current.values())
        elif isinstance(current, (list, tuple, set, frozenset)):
            stack.extend(current)
        if hasattr(current, '__dict__'):
            stack.append(vars(current))
    return total


class _RequestRows:
    """Narrow reader surface: source reads stay on the authorized snapshot."""
    def __init__(self, source, modules, permission, deadline):
        self.source, self.modules, self.permission, self.deadline = source, modules, permission, deadline
        self.cache, self.cache_bytes = OrderedDict(), 0

    def check_report_budget(self):
        if time.monotonic() >= self.deadline:
            _fail('这组查询的完整统计已超过时限，请减少子问题或限定客户后重试。', 'query_timeout')
        if _permission(self.source) != self.permission:
            _fail('查询期间账号读取权限已变化，请重新查询。', 'source_access_changed')

    def catalog(self):
        self.check_report_budget()
        return self.modules

    def _cached(self, key, load):
        self.check_report_budget()
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key][0]
        value = load()
        self.check_report_budget()
        # Reserve node/hash-table and (value,size) tuple overhead as well as
        # recursively measured retained values. Shared objects are overcounted
        # between entries, making this limit conservative rather than weaker.
        size = _bounded_size((key, value), MAX_REQUEST_CACHE_BYTES) + 256
        # Cache limits control retention only, not whether a valid report can
        # run. Oversized entries are read normally and never retained.
        if size <= MAX_REQUEST_CACHE_BYTES:
            while self.cache and self.cache_bytes + size > MAX_REQUEST_CACHE_BYTES:
                _, (_, removed) = self.cache.popitem(last=False)
                self.cache_bytes -= removed
            self.cache[key] = (value, size)
            self.cache_bytes += size
        return value

    def validated_report_headers(self, module, label):
        if module not in self.modules:
            _fail('复合查询请求了冻结范围外的来源。', 'source_integrity_failed')
        return self._cached(('headers', module.module_key, module.generation_id),
                            lambda: ChangxiangAIQueryService._rows(self.source, module, label))

    def validated_report_details(self, module, rid, child_table):
        if module not in self.modules or _CHILDREN.get(module.table_name) != child_table:
            _fail('复合查询请求了冻结范围外的详情。', 'source_integrity_failed')
        return self._cached(('details', module.module_key, module.generation_id, rid, child_table),
                            lambda: _detail_rows(self.source, module, rid, child_table))

    def close(self):
        self.cache.clear()
        self.cache_bytes = 0


def _validated_items(items, now):
    if not isinstance(items, (list, tuple)) or not 2 <= len(items) <= MAX_BUNDLE_ITEMS:
        _fail('复合查询应包含 2 至 6 个独立业务子问题。')
    output, identifiers = [], set()
    for item in items:
        if not isinstance(item, Mapping) or set(item) != {'id', 'title', 'question', 'payload'}:
            _fail('复合查询子问题参数不完整或包含未开放字段。')
        identifier, title, question = item['id'], item['title'], item['question']
        if (not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,39}', identifier)
                or identifier in identifiers):
            _fail('复合查询的子问题编号须唯一且格式正确。')
        for value, limit in ((title, 120), (question, 2000)):
            if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
                _fail('复合查询子问题标题或描述格式不正确。')
        if not isinstance(item['payload'], Mapping):
            _fail('复合查询子动作格式不正确。')
        payload = reports.pin_report_dates(item['payload'], question, now=now)
        reports._validated(payload)
        validate_business_action(question, payload)
        identifiers.add(identifier)
        output.append({'id': identifier, 'title': title.strip(), 'question': question.strip(), 'payload': payload})
    return output


def _assert_current(reader, modules, permission):
    if _permission(reader) != permission:
        _fail('查询期间账号读取权限已变化，请重新查询。', 'source_access_changed')
    if _catalog(reader) != modules:
        _fail('查询期间镜像批次已更新，请重新查询以获得同一批次的完整结果。', 'source_changed')


def _bundle_answer(sections, common):
    counts = Counter(section['status'] for section in sections)
    status = next(iter(counts)) if len(counts) == 1 else 'partial'
    labels = {'verified': '已核验', 'partial': '部分核验', 'insufficient': '证据不足', 'error': '未完成'}
    summary = '本次共 ' + str(len(sections)) + ' 项：' + '；'.join(f'{labels[key]} {counts[key]} 项' for key in labels if counts[key]) + '。请分别查看各项结果和口径。'
    return QueryAnswer(intent='compound_business_report', category_label='采购计划复合查询', answer=summary,
                       facts=(), records=(), record_count=0, evidence=('所有子报表共用同一账号权限及同一组已发布镜像批次。',),
                       warnings=(() if status == 'verified' else ('存在未能完整核验的子问题，不能将本次复合查询视为全部完成。',)),
                       verification_status=status, query_failure_count=counts['error'], report_sections=tuple(sections), **common)


def _fit_bundle(sections, common):
    """Keep every requested section; withhold entire oversized detail results."""
    for _ in range(len(sections) + 1):
        result = _bundle_answer(sections, common)
        if len(json.dumps(result.as_view(), ensure_ascii=False).encode()) <= MAX_BUNDLE_BYTES:
            return result
        candidates = [section for section in sections if section['error_code'] != 'bundle_result_too_large']
        if not candidates:
            break
        largest = max(candidates, key=lambda section: len(json.dumps(section['result'], ensure_ascii=False).encode()))
        withheld = QueryAnswer(intent=largest['result']['intent'],
                               answer='这项完整明细超出本次复合查询的展示容量，请缩小日期或客户范围后单独查询；本项未展示截断数据。',
                               facts=(), evidence=(), warnings=(), verification_status='insufficient', **common)
        largest.update(status='insufficient', error_code='bundle_result_too_large', result=asdict(withheld))
    _fail('整组问题内容过大，请减少子问题或缩短问题描述。', 'query_scope_too_large')


def business_report_bundle(reader, items, *, now):
    """Run 2..6 validated reports; source/permission failures are all-or-none."""
    items = _validated_items(items, now)
    deadline = time.monotonic() + MAX_BUNDLE_SECONDS
    permission = _permission(reader)
    snapshot = getattr(reader, 'detail_snapshot', None)
    sections = []
    try:
        modules = _catalog(reader)
        generation = ','.join(m.generation_id for m in modules)
        common = {'cutoff_label': _cutoff_label(min(m.activated_at for m in modules)),
                  'source_generation': generation, 'business_policy_version': PURCHASE_PLAN_POLICY_VERSION}
        with snapshot() if callable(snapshot) else nullcontext(reader) as source:
            _assert_current(source, modules, permission)
            request = _RequestRows(source, modules, permission, deadline)
            try:
                for item in items:
                    request.check_report_budget()
                    try:
                        result = reports._business_report(request, item['payload'], now=now)
                        if (result.source_generation != generation or result.business_policy_version != PURCHASE_PLAN_POLICY_VERSION
                                or result.report_sections):
                            _fail('子报表来源或口径与整组查询不一致。', 'source_integrity_failed')
                        status, error_code = result.verification_status, ''
                        if status not in {'verified', 'partial', 'insufficient'}:
                            _fail('子报表未返回可核验的完成状态。', 'source_integrity_failed')
                    except ChangxiangAIQueryError as exc:
                        if exc.code.startswith('source_') or exc.code == 'query_timeout':
                            raise
                        status, error_code = 'error', exc.code
                        result = QueryAnswer(intent=item['payload']['action'], answer=str(exc), facts=(), evidence=(),
                                             warnings=(), verification_status='error', **common)
                    sections.append({key: item[key] for key in ('id', 'title', 'question')} |
                                    {'status': status, 'error_code': error_code, 'result': asdict(result)})
                request.check_report_budget()
                _assert_current(source, modules, permission)
            finally:
                request.close()
        # A pinned SQLite reader can legitimately retain an older generation.
        # Consult the original live catalog after exiting the snapshot as well.
        _assert_current(reader, modules, permission)
    except ActiveCatalogReadError:
        _fail('复合查询的镜像来源无法通过完整性校验，整组结果未发布，请重试。', 'source_integrity_failed')
    except SourceIntegrityError as exc:
        _fail(str(exc), exc.code)
    return _fit_bundle(sections, common)


__all__ = ['business_report_bundle']
