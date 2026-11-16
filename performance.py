"""Cash-flow-aware returns with explicit periods and missing-data boundaries."""
from __future__ import annotations
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import math
from pathlib import Path

from account_config import data_path, read_json
import record_store
from transaction_ledger import ZERO, dec, event_key, replay, verify_materialized


def xirr(flows):
    grouped = defaultdict(float)
    for day, value in flows:
        grouped[date.fromisoformat(day)] += float(value)
    points = [(day, value) for day, value in sorted(grouped.items()) if value]
    if len(points) < 2 or points[0][0] == points[-1][0]:
        return None, '至少需要两个不同日期的有效现金流'
    if not any(v < 0 for _, v in points) or not any(v > 0 for _, v in points):
        return None, '现金流需同时包含投入与回收'
    signs = [v > 0 for _, v in points]
    if sum(a != b for a, b in zip(signs, signs[1:])) > 1:
        return None, '现金流多次变号，可能存在多个收益率解；不自动选择其中一个'
    start = points[0][0]
    timed = [((day - start).days / 365.0, value) for day, value in points]
    def npv(log_rate):
        # Scale all terms by the largest exponent to prevent overflow.
        exponent = [-log_rate * years for years, _ in timed]
        scale = max(exponent)
        return sum(value * math.exp(exp - scale) for (_, value), exp in zip(timed, exponent))
    lo, hi = -20.0, 20.0
    left, right = npv(lo), npv(hi)
    if left * right > 0:
        return None, '收益率超出可稳定求解范围'
    for _ in range(160):
        middle = (lo + hi) / 2
        value = npv(middle)
        if left * value <= 0:
            hi = middle
        else:
            lo, left = middle, value
    return math.expm1((lo + hi) / 2), None


def _record_valuation(raw, config_path, as_of):
    identity = raw.get('account_id', 'default')
    path = Path(config_path).resolve().parent / data_path(record_store.DEFAULT_DAILY, identity)
    if not path.exists():
        return None, None, '没有可用收盘记录'
    entries, issues = record_store.read_entries(path)
    if issues:
        return None, None, '收盘文件存在损坏行，停止收益估值'
    records = [r for _, r in record_store.select_entries(entries)]
    record_store.require_account(records, identity)
    candidates = [r for r in records if r.get('market_data_only') is not True and (as_of is None or r['trade_date'] == as_of)]
    if not candidates:
        return None, None, '指定日期没有真实账户快照'
    record = candidates[-1]
    day = record['trade_date']
    cash, book, _ = replay(raw['_ledger'], as_of=day)
    if record_store.account_issues(record):
        return None, day, '收盘快照缺少完整场内行情'
    if abs(dec(record['cash']) - cash) > Decimal('0.01'):
        return None, day, '收盘现金与该日流水不符，请对账'
    all_rows = record.get('rows', []) + record.get('off_rows', [])
    rows = {r['symbol']: r for r in all_rows}
    if len(rows) != len(all_rows):
        return None, day, '收盘快照包含重复证券，请核对原始记录'
    from pt import close_quote_issues
    if close_quote_issues(record, day):
        return None, day, '场内报价时间未经确认或不是对应日期收盘，停止收益估值'
    for symbol in set(rows) | set(book):
        expected = book.get(symbol, {}).get('shares', ZERO)
        row = rows.get(symbol, {})
        if not record_store.finite_number(row.get('shares', 0)) or abs(dec(row.get('shares', 0)) - expected) > Decimal('0.00000001'):
            return None, day, '收盘份额与该日流水不符，请对账'
        if expected and (not record_store.finite_number(row.get('price')) or dec(row['price']) <= 0):
            return None, day, '持仓价格缺失'
        if expected and symbol.startswith('OF') and (row.get('nav_date') != day or not str(row.get('price_source', '')).startswith('nav')):
            return None, day, '场外基金尚无对应日期确认净值，请先回补净值'
    total = cash + sum((p['shares'] * dec(rows[s]['price']) for s, p in book.items() if p['shares']), ZERO)
    return total, day, None


def ledger_report(config_path, as_of=None, closing_value=None):
    raw = read_json(config_path)
    verify_materialized(raw)
    ledger = raw['_ledger']
    start = ledger['opening']['date']
    note = None
    if closing_value is not None:
        if not as_of:
            raise ValueError('手动输入总资产时必须提供 --as-of 日期')
        value = dec(closing_value)
        source = '用户核对的期末总资产（含场内、场外与现金）'
    else:
        value, selected, note = _record_valuation(raw, config_path, as_of)
        as_of = as_of or selected
        source = '与流水核对后的收盘快照'
    if as_of is None:
        from zoneinfo import ZoneInfo
        as_of = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    as_of = date.fromisoformat(as_of).isoformat()
    from zoneinfo import ZoneInfo
    if as_of > datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat():
        raise ValueError('未来日期不能作为已实现的收益报告')
    if as_of < start:
        raise ValueError('报告日期早于已核对期初')
    cash, book, totals = replay(ledger, as_of=as_of)
    opening = ledger['opening']['market_value']
    profit, rate, rate_note = None, None, note
    flows = list(totals['external_flows'])
    if not totals['performance_complete']:
        rate_note = '期间存在无法归因的余额/份额核对调整；不能推算完整投资收益'
    elif opening is None:
        rate_note = '期初市值未知；不能用持仓成本代替期初市值'
    elif value is not None:
        opening = dec(opening)
        profit = value - opening + sum((v for _, v in flows), ZERO)
        rate, rate_note = xirr([(start, -opening), *flows, (as_of, value)])
    effective = [e for e in ledger['events'] if e['date'] <= as_of]
    voids = {e['target'] for e in effective if e['kind'] == 'void'}
    years = defaultdict(lambda: ZERO)
    for event in effective:
        if event_key(event) not in voids and event['kind'] in ('cash_dividend', 'reinvest_dividend'):
            years[event['date'][:4]] += dec(event['amount'])
    return {
        '账户': raw.get('account_id', 'default'), '统计开始': start, '统计截止': as_of,
        '期末资产': value, '估值依据': source, '期初市值': ledger['opening']['market_value'],
        '期间净投入': -sum((v for _, v in flows), ZERO), '期间含分红投资收益': profit,
        '年化资金收益率_XIRR': rate, '收益率说明': rate_note,
        '账面已实现收益': totals['realized_pnl'] if totals['realized_complete'] else None,
        '已知成本部分的已实现收益': totals['realized_pnl'],
        '累计分红_税费前_含再投': totals['dividends'], '累计费用': totals['fees'],
        '分年度分红': dict(years), '证券明细': totals['by_symbol'],
        '现金': cash, '持仓': book,
        '口径': '仅统计期初之后已确认流水；账面已实现收益继承期初成本。分红已在资产或现金流中体现，不重复加到总收益。',
        '时间加权收益率': None, '时间加权收益率说明': '需要每次出入金前后的完整估值；当前不从日末快照推算',
    }
