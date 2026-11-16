"""Confirmed transactions and account balances committed in one atomic document.

The private portfolio JSON owns both `_ledger` and materialized balances. Quotes
never create fills. Reports/CSV exports are disposable views, not another ledger.
"""
from __future__ import annotations

import argparse
import copy
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import re

from account_config import read_json, validate_config
import record_store

ZERO = Decimal('0')
CENT = Decimal('0.01')
FIELDS = ('id', 'date', 'kind', 'symbol', 'shares', 'price', 'amount', 'fee',
          'funding', 'source', 'reason', 'ratio', 'unit_cost', 'target', 'plan_id')
KINDS = {'buy', 'sell', 'cash_dividend', 'reinvest_dividend', 'deposit', 'withdrawal',
         'fee', 'split', 'adjustment', 'cash_adjustment', 'void'}


def dec(value, label='数值', *, nonnegative=True):
    if isinstance(value, bool):
        raise ValueError(f'{label} 不是有效数字')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f'{label} 不是有效数字') from None
    if not result.is_finite() or (nonnegative and result < 0):
        raise ValueError(f'{label} 必须是非负有限数值')
    return result


def money(value):
    return dec(value).quantize(CENT, rounding=ROUND_HALF_UP)


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def balances(raw):
    validate_config(raw)
    result = {'cash': str(dec(raw.get('cash', 0))), 'positions': {}}
    for key in ('positions', 'off_positions'):
        for item in raw.get(key, []):
            symbol = ('OF' if key == 'off_positions' else item['exchange'].upper()) + item['code']
            result['positions'][symbol] = {'shares': str(dec(item.get('shares', 0))),
                'cost': None if item.get('cost') in (None, '', 'null') else str(dec(item['cost']))}
    return result


def normalize_event(row):
    if not isinstance(row, dict):
        raise ValueError('每条流水必须为对象')
    unknown = set(row) - set(FIELDS) - {'recorded_at'}
    if unknown:
        raise ValueError('无法识别流水字段：' + ', '.join(sorted(unknown)))
    event = {key: str(row.get(key) if row.get(key) is not None else '').strip() for key in FIELDS}
    for key in ('id', 'source'):
        if not event[key]:
            raise ValueError(f'流水必须有稳定的 {key}，用于防重和追溯')
    if ':' in event['source'] or any(ord(c) < 32 for c in event['source'] + event['id']):
        raise ValueError('source 不能含冒号，流水标识不能含控制字符')
    if event['kind'] not in KINDS:
        raise ValueError('不支持的流水类型：' + event['kind'])
    event['date'] = date.fromisoformat(event['date']).isoformat()
    from zoneinfo import ZoneInfo
    if event['date'] > datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat():
        raise ValueError('未来日期不能作为已确认流水')
    event['symbol'] = event['symbol'].upper()
    kind = event['kind']
    if kind in {'buy', 'sell', 'cash_dividend', 'reinvest_dividend', 'split', 'adjustment'}:
        if not re.fullmatch(r'(SH|SZ|OF)\d{6}', event['symbol']):
            raise ValueError('流水代码必须为 SH/SZ/OF 加六位数字')
    elif event['symbol']:
        raise ValueError('现金流水和撤销流水不应填写证券代码')
    event['funding'] = event['funding'] or 'account'
    if event['funding'] not in ('account', 'external'):
        raise ValueError('funding 必须为 account（账户现金）或 external（账户外资金）')
    if event['funding'] == 'external' and kind not in ('buy', 'sell', 'cash_dividend', 'fee'):
        raise ValueError(f'{kind} 不接受 funding=external')
    for key in ('shares', 'price', 'amount', 'fee', 'ratio', 'unit_cost'):
        if event[key]:
            event[key] = str(dec(event[key], key))
    event['fee'] = str(money(event['fee'] or 0))
    if kind in ('buy', 'sell', 'reinvest_dividend'):
        if not event['shares'] or dec(event['shares']) <= 0:
            raise ValueError('成交份额必须为正数，不能用估值推算')
        if not event['amount']:
            if not event['price'] or dec(event['price']) <= 0:
                raise ValueError('需要真实成交金额或成交价格')
            gross = money(dec(event['shares']) * dec(event['price']))
            event['amount'] = str(gross + (dec(event['fee']) if kind == 'reinvest_dividend' else ZERO))
        if event['price']:
            expected = money(dec(event['shares']) * dec(event['price']))
            gross = money(event['amount']) - (dec(event['fee']) if kind == 'reinvest_dividend' else ZERO)
            if abs(expected - gross) > CENT:
                raise ValueError('成交金额与份额×成交价格不符（允许 0.01 元舍入差）')
    if kind in ('buy', 'sell', 'cash_dividend', 'reinvest_dividend', 'deposit', 'withdrawal', 'fee'):
        if not event['amount'] or money(event['amount']) <= 0:
            raise ValueError('金额必须为正数')
        event['amount'] = str(money(event['amount']))
    if kind == 'split' and (not event['ratio'] or dec(event['ratio']) <= 0):
        raise ValueError('拆分比例必须为正数')
    if kind in ('adjustment', 'cash_adjustment', 'void') and not event['reason']:
        raise ValueError('核对调整或撤销必须注明原因')
    if kind == 'adjustment' and not event['shares']:
        raise ValueError('份额核对必须提供真实总份额')
    if kind == 'cash_adjustment' and not event['amount']:
        raise ValueError('现金核对必须提供真实余额')
    if kind == 'void' and not event['target']:
        raise ValueError('撤销必须指定原流水标识 source:id')
    if kind == 'reinvest_dividend' and dec(event['fee']) >= money(event['amount']):
        raise ValueError('再投扣费必须小于分红金额')
    if kind in ('deposit', 'withdrawal', 'fee', 'split', 'adjustment', 'cash_adjustment', 'void') and dec(event['fee']):
        raise ValueError('此类型不接受附加 fee；费用请使用单独的 fee 流水')
    exclusive = {'ratio': {'split'}, 'unit_cost': {'adjustment'}, 'target': {'void'}, 'plan_id': {'buy'},
                 'shares': {'buy', 'sell', 'reinvest_dividend', 'adjustment'},
                 'price': {'buy', 'sell', 'reinvest_dividend'},
                 'amount': {'buy', 'sell', 'cash_dividend', 'reinvest_dividend', 'deposit', 'withdrawal', 'fee', 'cash_adjustment'}}
    for field, kinds in exclusive.items():
        if event[field] and kind not in kinds:
            raise ValueError(f'{kind} 不应填写 {field}，请检查 CSV 映射')
    return event


def event_key(event):
    return event['source'] + ':' + event['id']


def replay(ledger, *, as_of=None):
    validate_ledger(ledger)
    opening = ledger['opening']
    cash = dec(opening['balances']['cash'])
    book = {symbol: {'shares': dec(p['shares']), 'cost': None if p['cost'] is None else dec(p['cost'])}
            for symbol, p in opening['balances']['positions'].items()}
    events = [e for e in ledger['events'] if as_of is None or e['date'] <= as_of]
    keys = {event_key(e): e for e in events}
    voids = set()
    for event in events:
        if event['kind'] == 'void':
            target = event['target']
            if target not in keys or keys[target]['kind'] == 'void' or target in voids:
                raise ValueError('撤销目标不存在、已撤销或本身是撤销记录')
            if event['date'] < keys[target]['date']:
                raise ValueError('撤销日期不能早于原流水')
            voids.add(target)
    totals = {'dividends': ZERO, 'fees': ZERO, 'realized_pnl': ZERO, 'realized_complete': True,
              'performance_complete': True, 'external_flows': [], 'by_symbol': {}}
    for event in sorted(events, key=lambda e: e['date']):
        if event['kind'] == 'void' or event_key(event) in voids:
            continue
        if event['date'] < opening['date']:
            raise ValueError('流水日期早于已核对的期初日期')
        kind, symbol = event['kind'], event['symbol']
        amount, fee = money(event['amount'] or 0), money(event['fee'])
        shares = dec(event['shares'] or 0)
        external = event['funding'] == 'external'
        position = book.setdefault(symbol, {'shares': ZERO, 'cost': None}) if symbol else None
        stat = totals['by_symbol'].setdefault(symbol, {'dividends': ZERO, 'fees': ZERO, 'realized_pnl': ZERO, 'realized_complete': True}) if symbol else None
        flow, delta = ZERO, ZERO
        if kind in ('buy', 'reinvest_dividend'):
            acquisition = amount + fee if kind == 'buy' else amount
            old = position['shares']
            basis = None if old and position['cost'] is None else old * (position['cost'] or ZERO)
            position['shares'] += shares
            position['cost'] = None if basis is None else (basis + acquisition) / position['shares']
            if kind == 'buy':
                delta = -acquisition
            else:
                totals['dividends'] += amount
                stat['dividends'] += amount
        elif kind == 'sell':
            if shares > position['shares']:
                raise ValueError(f'{symbol} 卖出份额超过当时持仓')
            if amount < fee:
                raise ValueError('卖出费用超过成交金额')
            if position['cost'] is None:
                totals['realized_complete'] = stat['realized_complete'] = False
            else:
                realized = amount - fee - shares * position['cost']
                totals['realized_pnl'] += realized
                stat['realized_pnl'] += realized
            position['shares'] -= shares
            if position['shares'] == 0:
                position['cost'] = None
            delta = amount - fee
        elif kind == 'cash_dividend':
            if fee > amount:
                raise ValueError('分红扣费不能超过分红金额')
            totals['dividends'] += amount
            stat['dividends'] += amount
            delta = amount - fee
        elif kind == 'deposit':
            delta, flow = amount, -amount
        elif kind == 'withdrawal':
            delta, flow = -amount, amount
        elif kind == 'fee':
            delta = -amount
            fee = amount
        elif kind == 'split':
            ratio = dec(event['ratio'])
            position['shares'] *= ratio
            if position['cost'] is not None:
                position['cost'] /= ratio
        elif kind == 'adjustment':
            position['shares'] = shares
            position['cost'] = dec(event['unit_cost']) if event['unit_cost'] else None
            totals['performance_complete'] = False
        elif kind == 'cash_adjustment':
            cash = amount
            totals['performance_complete'] = False
        if kind not in ('deposit', 'withdrawal') and external:
            flow = delta
        else:
            cash += delta
        if cash < 0:
            raise ValueError('账户现金不足；若由账户外资金支付，请明确 funding=external')
        totals['fees'] += fee
        if stat:
            stat['fees'] += fee
        if flow:
            totals['external_flows'].append((event['date'], flow))
    return cash, book, totals


def validate_ledger(ledger):
    """Check stored history as strictly as an incoming import before using it."""
    try:
        if not isinstance(ledger, dict) or ledger.get('version') != 1:
            raise ValueError('账本版本无效')
        opening = ledger['opening']
        start = date.fromisoformat(opening['date']).isoformat()
        from zoneinfo import ZoneInfo
        if start > datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat():
            raise ValueError('期初不能是未来日期')
        dec(opening['balances']['cash'])
        if opening['market_value'] is not None:
            dec(opening['market_value'])
        for symbol, position in opening['balances']['positions'].items():
            if not re.fullmatch(r'(SH|SZ|OF)[0-9]{6}', symbol):
                raise ValueError('期初证券代码无效')
            dec(position['shares'])
            if position['cost'] is not None:
                dec(position['cost'])
        if not isinstance(ledger['events'], list):
            raise ValueError('流水必须为数组')
        keys = set()
        for stored in ledger['events']:
            event = normalize_event(stored)
            if any(stored.get(k) != event[k] for k in FIELDS):
                raise ValueError('已存流水格式被修改，请核对原始记录')
            key = event_key(event)
            if key in keys:
                raise ValueError('已存流水存在重复标识：' + key)
            keys.add(key)
            if event['date'] < start:
                raise ValueError('流水日期早于已核对的期初日期')
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError('账本结构损坏，请核对原始记录') from exc


def _same_balances(raw, cash, book):
    current = balances(raw)
    if dec(current['cash']) != cash:
        return False
    for symbol in set(current['positions']) | set(book):
        a = current['positions'].get(symbol, {'shares': '0', 'cost': None})
        b = book.get(symbol, {'shares': ZERO, 'cost': None})
        if dec(a['shares']) != b['shares']:
            return False
        if b['shares'] and (None if a['cost'] is None else dec(a['cost'])) != b['cost']:
            return False
    return True


def verify_materialized(raw):
    ledger = raw.get('_ledger')
    if not ledger or ledger.get('version') != 1:
        raise ValueError('请先用 ledger init 建立已核对的期初账户')
    if ledger['account_id'] != raw.get('account_id', 'default'):
        raise ValueError('账户编号与流水编号不一致')
    cash, book, _ = replay(ledger)
    if not _same_balances(raw, cash, book):
        raise ValueError('账户余额被流水以外的操作修改；请恢复备份或核对，不能覆盖该修改')


def materialize(raw):
    cash, book, _ = replay(raw['_ledger'])
    raw['cash'] = str(cash)
    for symbol, value in book.items():
        key = 'off_positions' if symbol.startswith('OF') else 'positions'
        items = raw.setdefault(key, [])
        found = next((p for p in items if p['code'] == symbol[2:] and (key == 'off_positions' or p['exchange'].upper() == symbol[:2])), None)
        if found is None:
            found = {'code': symbol[2:], 'name': symbol}
            if key == 'positions':
                found['exchange'] = symbol[:2]
            items.append(found)
        found['shares'] = str(value['shares'])
        found['cost'] = None if value['cost'] is None else str(value['cost'])
    validate_config(raw)


def mutate(path, operation, *, apply=False, expected_sha256=None):
    path = Path(path).resolve()
    with record_store.record_lock(path):
        original = path.read_bytes()
        if expected_sha256 and sha(original) != expected_sha256:
            raise ValueError('账户自预览后已变化，请重新预览')
        raw = json.loads(original)
        validate_config(raw)
        result = operation(raw)
        payload = (json.dumps(raw, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()
        if apply and json.loads(original) != raw:
            if path.read_bytes() != original:
                raise ValueError('账户在操作期间发生变化，停止保存')
            record_store.backup_file(path, 'before_confirmed_ledger')
            if path.read_bytes() != original:
                raise ValueError('账户在备份期间发生变化，停止保存')
            record_store.atomic_write(path, payload)
        return result, raw, sha(original)


def initialize(path, start, *, opening_value=None, apply=False, expected_sha256=None):
    start = date.fromisoformat(start).isoformat()
    from zoneinfo import ZoneInfo
    if start > datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat():
        raise ValueError('期初不能是未来日期')
    def operation(raw):
        if raw.get('_ledger'):
            raise ValueError('已存在流水期初，不能覆盖；新账户请使用独立配置')
        value = None if opening_value is None else str(money(opening_value))
        raw['_ledger'] = {'version': 1, 'account_id': raw.get('account_id', 'default'),
            'opening': {'date': start, 'balances': balances(raw), 'market_value': value}, 'events': []}
        return {'期初日期': start, '期初市值': value, '说明': '期初市值须来自已核对账户，不按持仓成本推算'}
    return mutate(path, operation, apply=apply, expected_sha256=expected_sha256)


def import_events(path, rows, *, apply=False, expected_sha256=None):
    normalized = [normalize_event(row) for row in rows]
    def operation(raw):
        verify_materialized(raw)
        existing = {event_key(e): e for e in raw['_ledger']['events']}
        added, duplicates = [], []
        for event in normalized:
            key = event_key(event)
            if key in existing:
                old = {k: existing[key].get(k, '') for k in FIELDS}
                if old != event:
                    raise ValueError(f'{key} 已存在但内容不同；请追加撤销与更正流水')
                duplicates.append(key)
                continue
            if event['plan_id']:
                plan = next((p for p in raw.get('_plans', []) if p['id'] == event['plan_id']), None)
                if not plan or plan['symbol'] != event['symbol'] or event['kind'] != 'buy':
                    raise ValueError('确认流水与定投计划不匹配')
                voided = {e['target'] for e in existing.values() if e['kind'] == 'void'}
                if any(e.get('plan_id') == event['plan_id'] and event_key(e) not in voided for e in existing.values()):
                    raise ValueError('该计划已有确认流水，不能重复确认')
            stored = {**event, 'recorded_at': datetime.now().astimezone().isoformat(timespec='seconds')}
            raw['_ledger']['events'].append(stored)
            existing[key] = stored
            added.append(key)
        before = balances(raw)
        materialize(raw)
        return {'新增流水': added, '重复跳过': duplicates, '变更前': before, '变更后': balances(raw)}
    return mutate(path, operation, apply=apply, expected_sha256=expected_sha256)


def read_csv(path, mapping=None):
    mapping = mapping or {}
    with Path(path).open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError('CSV 缺少表头')
        rows = []
        for number, row in enumerate(reader, 2):
            if None in row:
                raise ValueError(f'CSV 第 {number} 行列数不匹配')
            try:
                mapped = {mapping.get(k, k): v for k, v in row.items() if mapping.get(k, k) is not None}
                rows.append(normalize_event(mapped))
            except ValueError as exc:
                raise ValueError(f'CSV 第 {number} 行：{exc}') from exc
    return rows


def prepare_plans(path, trade_date, *, apply=False):
    import pt
    import market_calendar
    day = date.fromisoformat(trade_date)
    if market_calendar.latest_completed_day(pt._now_cn()) != trade_date:
        raise ValueError('定投计划只对最近已确认完成的交易日生成；历史实际成交请直接录入流水')
    def operation(raw):
        plans = raw.setdefault('_plans', [])
        existing = {p['id'] for p in plans}
        added = []
        for item in raw.get('off_positions', []):
            if pt._is_off_auto_add_skipped(item, trade_date):
                continue
            amount, _, warnings = pt._calc_off_auto_add_amount(item, day)
            if warnings:
                raise ValueError('；'.join(warnings))
            if amount <= 0:
                continue
            symbol = 'OF' + item['code']
            identity = f"{raw.get('account_id', 'default')}:{trade_date}:{symbol}"
            if identity not in existing:
                plan = {'id': identity, 'date': trade_date, 'symbol': symbol,
                        'amount': str(money(amount)), 'status': 'pending'}
                plans.append(plan)
                added.append(plan)
        return added
    return mutate(path, operation, apply=apply)[0]


def reconcile(path, statement):
    raw = read_json(path)
    verify_materialized(raw)
    statement_raw = read_json(statement)
    if statement_raw.get('account_id', 'default') != raw.get('account_id', 'default'):
        raise ValueError('对账单属于不同账户')
    actual, expected = balances(raw), balances(statement_raw)
    diffs = []
    if dec(actual['cash']) != dec(expected['cash']):
        diffs.append({'字段': 'cash', '账本': actual['cash'], '对账单': expected['cash']})
    for symbol in sorted(set(actual['positions']) | set(expected['positions'])):
        for field in ('shares', 'cost'):
            a = actual['positions'].get(symbol, {}).get(field)
            b = expected['positions'].get(symbol, {}).get(field)
            if (None if a is None else dec(a)) != (None if b is None else dec(b)):
                diffs.append({'代码': symbol, '字段': field, '账本': a, '对账单': b})
    return diffs


def json_safe(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description='真实交易、分红与出入金；默认预览，--apply 才保存')
    parser.add_argument('--config', type=Path, default=Path('portfolio.json'))
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init', help='建立已核对的期初，不推算历史交易')
    init.add_argument('--date', required=True)
    init.add_argument('--opening-value', help='期初场内外总市值含现金，缺失时不计算完整收益率')
    imp = sub.add_parser('import', help='导入标准 CSV 或用映射文件导入券商 CSV')
    imp.add_argument('file', type=Path)
    imp.add_argument('--mapping', type=Path, help='原表头到标准字段的 JSON 映射；null 表示忽略')
    add = sub.add_parser('add', help='录入一条已确认流水')
    for field in FIELDS:
        add.add_argument('--' + field.replace('_', '-'), required=field in ('id', 'date', 'kind', 'source'), default='')
    for command in (init, imp, add):
        command.add_argument('--apply', action='store_true')
        command.add_argument('--expected-sha256', help='使用预览返回的校验值，防止确认期间覆盖其他修改')
    plan = sub.add_parser('plan', help='生成待确认定投计划，绝不按估值增加份额')
    plan.add_argument('--date', required=True)
    plan.add_argument('--apply', action='store_true')
    sub.add_parser('plans', help='查看计划及确认状态')
    export = sub.add_parser('export', help='导出全部流水，保留撤销历史')
    export.add_argument('--out', type=Path, required=True)
    rec = sub.add_parser('reconcile', help='核对账户 JSON 对账单，只报告差异')
    rec.add_argument('statement', type=Path)
    report = sub.add_parser('report', help='统计真实分红、费用、已实现收益和资金收益率')
    report.add_argument('--as-of')
    report.add_argument('--value', help='该日期已核对的场内外总资产含现金')
    report.add_argument('--out', type=Path, help='可选保存 JSON 报告')
    args = parser.parse_args(argv)
    try:
        if args.command == 'init':
            result, _, version = initialize(args.config, args.date, opening_value=args.opening_value, apply=args.apply, expected_sha256=args.expected_sha256)
        elif args.command in ('add', 'import'):
            rows = [{k: getattr(args, k) for k in FIELDS}] if args.command == 'add' else read_csv(args.file, read_json(args.mapping) if args.mapping else None)
            result, _, version = import_events(args.config, rows, apply=args.apply, expected_sha256=args.expected_sha256)
        elif args.command == 'plan':
            result = prepare_plans(args.config, args.date, apply=args.apply)
        elif args.command == 'plans':
            raw = read_json(args.config)
            events = raw.get('_ledger', {}).get('events', [])
            voided = {e['target'] for e in events if e['kind'] == 'void'}
            confirmed = {e.get('plan_id') for e in events if e['kind'] == 'buy' and event_key(e) not in voided}
            result = [{**p, 'status': 'confirmed' if p['id'] in confirmed else 'pending'} for p in raw.get('_plans', [])]
        elif args.command == 'reconcile':
            result = {'差异': reconcile(args.config, args.statement), '说明': '未修改账户；差异应按真实交易或明确核对调整处理'}
        elif args.command == 'export':
            import io
            raw = read_json(args.config)
            verify_materialized(raw)
            output = io.StringIO(newline='')
            writer = csv.DictWriter(output, fieldnames=FIELDS + ('recorded_at',))
            writer.writeheader()
            writer.writerows(raw['_ledger']['events'])
            record_store.write_derived(args.out, ('\ufeff' + output.getvalue()).encode(), sources=[args.config])
            result = {'导出': str(args.out), '条数': len(raw['_ledger']['events'])}
        else:
            from performance import ledger_report
            result = ledger_report(args.config, args.as_of, args.value)
            if args.out:
                record_store.write_derived(args.out, json.dumps(json_safe(result), ensure_ascii=False, indent=2).encode(), sources=[args.config])
        if args.command in ('init', 'add', 'import'):
            result = {'状态': '已保存' if args.apply else '仅预览', '预览账户校验值': version, '结果': result}
        elif args.command == 'plan':
            result = {'状态': '已保存待确认计划' if args.apply else '仅预览', '计划': result}
        print(json.dumps(json_safe(result), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, KeyError, InvalidOperation) as exc:
        print(f'[ERROR] {exc}')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
