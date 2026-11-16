"""Dated index valuations, ETF trading references and disclosed holding overlap.

Fundamental observations are imported from attributed source files. No provider
with an unverified PE/PB/dividend definition is silently substituted.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import date, datetime, timedelta
import itertools
import json
from pathlib import Path
import re

from account_config import data_path, is_reference, read_json, validate_config
import record_store
from transaction_ledger import dec, json_safe

INDEX_METRICS = ('pe_ttm', 'pb', 'index_dividend_yield')
ETF_METRICS = ('price', 'unit_nav', 'turnover', 'bid', 'ask', 'distribution_per_share')
OBSERVATION_FIELDS = ('entity_type', 'entity_id', 'as_of', 'metric', 'value', 'source',
                      'basis', 'frequency', 'currency', 'observed_at')


def today():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()


def normalize_observation(row):
    unknown = set(row) - set(OBSERVATION_FIELDS)
    if unknown:
        raise ValueError('未知估值字段：' + ', '.join(sorted(unknown)))
    item = {key: str(row.get(key) if row.get(key) is not None else '').strip() for key in OBSERVATION_FIELDS}
    if item['entity_type'] not in ('index', 'etf'):
        raise ValueError('entity_type 必须是 index 或 etf')
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', item['entity_id']):
        raise ValueError('指数或 ETF 标识无效')
    if item['entity_type'] == 'etf' and not re.fullmatch(r'(SH|SZ)\d{6}', item['entity_id']):
        raise ValueError('ETF 代码必须带 SH/SZ 前缀')
    item['as_of'] = date.fromisoformat(item['as_of']).isoformat()
    if item['as_of'] > today():
        raise ValueError('不接受未来日期的已发布估值')
    allowed = INDEX_METRICS if item['entity_type'] == 'index' else ETF_METRICS
    if item['metric'] not in allowed:
        raise ValueError('指标与主体类型不匹配；指数股息率和 ETF 实际派息不能混用')
    if not item['source'] or not item['basis']:
        raise ValueError('估值必须注明来源 source 和计算口径 basis')
    item['frequency'] = item['frequency'] or 'daily'
    if item['frequency'] not in ('daily', 'monthly', 'event'):
        raise ValueError('frequency 必须是 daily/monthly/event')
    item['currency'] = item['currency'] or 'CNY'
    if item['currency'] != 'CNY':
        raise ValueError('当前仅支持人民币口径；不能直接比较不同币种')
    value = dec(item['value'], '估值', nonnegative=item['metric'] != 'pe_ttm')
    if item['metric'] in ('price', 'unit_nav', 'bid', 'ask', 'pb') and value <= 0:
        raise ValueError('价格、净值、买卖报价和 PB 必须为正数')
    item['value'] = str(value)
    if item['observed_at']:
        stamp = datetime.fromisoformat(item['observed_at'])
        if stamp.tzinfo is None or stamp.date().isoformat() != item['as_of']:
            raise ValueError('observed_at 须带时区且与 as_of 日期一致')
    return item


def load_lines(path):
    path = Path(path)
    if not path.exists():
        return []
    values = []
    for number, text in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not text.strip():
            continue
        try:
            value = json.loads(text)
            if not isinstance(value, dict):
                raise ValueError('记录必须为对象')
            values.append(value)
        except ValueError as exc:
            raise ValueError(f'{path}:{number}: {exc}') from exc
    return values


def append_observations(path, items, *, apply=False, normalize=normalize_observation):
    items = [normalize(item) for item in items]
    path = Path(path)
    with record_store.record_lock(path):
        original = path.read_bytes() if path.exists() else b''
        old = load_lines(path)
        # Compare with the latest revision of each logical observation, so a
        # correction back to an earlier value is still represented as a revision.
        key = lambda r: tuple(r.get(k) for k in ('entity_type', 'entity_id', 'metric', 'as_of', 'basis', 'frequency', 'source'))
        latest = {key(r): r for r in old}
        added = []
        for item in items:
            identity = key(item)
            if latest.get(identity) != item:
                added.append(item)
                latest[identity] = item
        if apply and added:
            if (path.read_bytes() if path.exists() else b'') != original:
                raise ValueError('估值文件已变化，请重跑')
            if path.exists():
                record_store.backup_file(path, 'before_valuation_import')
            if (path.read_bytes() if path.exists() else b'') != original:
                raise ValueError('估值文件在备份期间已变化')
            prefix = original + (b'\n' if original and not original.endswith(b'\n') else b'')
            record_store.atomic_write(path, prefix + ''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in added).encode())
        return {'状态': '已保存' if apply else '仅预览', '新增或修订': len(added), '重复跳过': len(items) - len(added), '记录': added}


def read_source_csv(path, mapping=None):
    with Path(path).open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError('CSV 缺少表头')
        result = []
        for number, row in enumerate(reader, 2):
            if None in row:
                raise ValueError(f'CSV 第 {number} 行列数不一致')
            result.append({(mapping or {}).get(k, k): v for k, v in row.items() if (mapping or {}).get(k, k) is not None})
        return result


def metric_summary(observations, entity_type, entity_id, metric, as_of, years=5, minimum=60):
    matches = [r for r in observations if r['entity_type'] == entity_type and r['entity_id'] == entity_id and r['metric'] == metric and r['as_of'] <= as_of]
    if not matches:
        return {'value': None, 'status': '缺少注明来源的数据', 'percentile': None}
    current = max(enumerate(matches), key=lambda x: (x[1]['as_of'], x[0]))[1]
    value = dec(current['value'], nonnegative=False)
    base = {**current, 'value': value, 'percentile': None,
            'age_days': (date.fromisoformat(as_of) - date.fromisoformat(current['as_of'])).days}
    if metric == 'pe_ttm' and value <= 0:
        return {**base, 'status': '亏损或无有效正 PE，不能按低 PE 判断便宜'}
    end = date.fromisoformat(as_of)
    try:
        start = end.replace(year=end.year - years)
    except ValueError:
        start = end.replace(year=end.year - years, day=28)
    same = [r for r in matches if all(r[k] == current[k] for k in ('source', 'basis', 'frequency', 'currency')) and r['as_of'] >= start.isoformat()]
    # One monthly observation per month, keeping the latest day/revision.
    by_day = {}
    for row in sorted(same, key=lambda r: r['as_of']):
        period = row['as_of'][:7] if current['frequency'] == 'monthly' else row['as_of']
        by_day[period] = dec(row['value'], nonnegative=False)
    values = [v for v in by_day.values() if metric != 'pe_ttm' or v > 0]
    base.update(samples=len(values), window_start=min(by_day) if by_day else None,
                window_end=max(by_day) if by_day else None, requested_years=years)
    if len(values) < minimum:
        return {**base, 'status': f'同来源同口径样本不足 {minimum} 个，暂不计算历史分位'}
    # Midrank avoids assigning a constant series both 0% and 100%.
    rank = (sum(v < value for v in values) + sum(v == value for v in values) / 2) / len(values) * 100
    return {**base, 'percentile': rank, 'status': '按实际可用样本区间计算；高低分位不是买卖指令'}


def normalize_holdings(row):
    required = {'etf', 'as_of', 'kind', 'holding_id', 'weight_pct', 'source'}
    if not required.issubset(row):
        raise ValueError('成分数据缺少字段：' + ', '.join(sorted(required - set(row))))
    item = {k: str(row[k]).strip() for k in required}
    if not re.fullmatch(r'(SH|SZ)\d{6}', item['etf']) or item['kind'] not in ('holding', 'sector'):
        raise ValueError('成分 ETF 或分类无效')
    item['as_of'] = date.fromisoformat(item['as_of']).isoformat()
    if item['as_of'] > today() or not item['holding_id'] or not item['source']:
        raise ValueError('成分数据需要有效日期、标识和来源')
    weight = dec(item['weight_pct'])
    if weight > 100:
        raise ValueError('单项权重超过 100%')
    item['weight_pct'] = str(weight)
    return item


def import_holdings(path, rows, *, apply=False):
    items = [normalize_holdings(r) for r in rows]
    groups = defaultdict(list)
    for item in items:
        groups[(item['etf'], item['as_of'], item['kind'], item['source'])].append(item)
    snapshots = []
    for (etf, day, kind, source), values in groups.items():
        if len({r['holding_id'] for r in values}) != len(values):
            raise ValueError('同一成分快照包含重复标识')
        coverage = sum((dec(v['weight_pct']) for v in values), dec(0))
        if coverage > 100:
            raise ValueError('成分权重总和超过 100%')
        snapshots.append({'entity_type': 'holdings', 'entity_id': etf, 'as_of': day,
                          'metric': kind, 'basis': 'disclosed_weight_pct', 'frequency': 'event',
                          'source': source, 'coverage_pct': str(coverage),
                          'weights': {v['holding_id']: v['weight_pct'] for v in values}})
    return append_observations(path, snapshots, apply=apply, normalize=lambda x: x)


def overlap_report(snapshots, symbols, as_of):
    selected = {}
    for row in snapshots:
        if row['as_of'] <= as_of and row['entity_id'] in symbols:
            key = row['entity_id'], row['metric']
            if key not in selected or row['as_of'] >= selected[key]['as_of']:
                selected[key] = row
    result = []
    for a, b in itertools.combinations(sorted(symbols), 2):
        left, right = selected.get((a, 'holding')), selected.get((b, 'holding'))
        if not left or not right:
            result.append({'ETF': [a, b], '重合权重下限%': None, '说明': '缺少成分披露'})
            continue
        common = set(left['weights']) & set(right['weights'])
        overlap = sum((min(dec(left['weights'][s]), dec(right['weights'][s])) for s in common), dec(0))
        result.append({'ETF': [a, b], '重合权重下限%': overlap,
                       '披露日期': [left['as_of'], right['as_of']],
                       '披露覆盖率%': [left['coverage_pct'], right['coverage_pct']],
                       '来源': [left['source'], right['source']],
                       '说明': '仅比较已披露部分；不同披露日期时仅供近似观察'})
    return {'成分重合': result, '行业分布': {symbol: selected[(symbol, 'sector')]
            for symbol in symbols if (symbol, 'sector') in selected}}


def build_report(config, observations, holdings, as_of, *, years=5, minimum=60):
    if years < 1 or minimum < 2:
        raise ValueError('历史年数须大于零，最少样本数须至少为 2')
    as_of = date.fromisoformat(as_of).isoformat()
    cfg = validate_config(config)
    definitions = {(p['exchange'].upper() + p['code']): p for p in config.get('positions', [])}
    rows = []
    references = [p for p in cfg.positions if is_reference(p)]
    for position in references:
        index = definitions[position.symbol].get('index_id')
        indices = {metric: metric_summary(observations, 'index', index, metric, as_of, years, minimum) if index else
                   {'value': None, 'percentile': None, 'status': '请按基金最新披露填写 index_id'} for metric in INDEX_METRICS}
        quotes = {metric: metric_summary(observations, 'etf', position.symbol, metric, as_of, years, minimum) for metric in ETF_METRICS if metric != 'distribution_per_share'}
        price, nav, bid, ask = (quotes[k] for k in ('price', 'unit_nav', 'bid', 'ask'))
        premium, spread = None, None
        if price['value'] is not None and nav['value'] is not None and price['as_of'] == nav['as_of'] and price['basis'] == 'close' and nav['basis'] == 'unit_nav':
            premium = (price['value'] / nav['value'] - 1) * 100
        if bid['value'] is not None and ask['value'] is not None and bid.get('observed_at') and bid['observed_at'] == ask.get('observed_at') and ask['value'] >= bid['value']:
            spread = (ask['value'] - bid['value']) / ((ask['value'] + bid['value']) / 2) * 100
        distributions = [r for r in observations if r['entity_type'] == 'etf' and r['entity_id'] == position.symbol and r['metric'] == 'distribution_per_share' and r['as_of'] <= as_of]
        # Same-date corrections replace only the report view, not original rows.
        distributions = list({(r['as_of'], r['source'], r['basis']): r for r in distributions}.values())
        rows.append({'ETF': position.symbol, '名称': position.name, '跟踪指数': index,
                     '指数估值': indices, '交易数据': quotes, '同日收盘溢折价%': premium,
                     '同一时点买卖价差%': spread, '已导入每份派息记录': distributions,
                     '说明': '指数股息率与 ETF 实际派息分别展示；溢折价需同日收盘价和单位净值'})
    return {'截止日期': as_of, '参考标的': rows,
            **overlap_report(holdings, {p.symbol for p in references}, as_of),
            '口径': '指数股息率以百分数输入；PE/PB 为倍数。数据来源、计算口径、频率和实际样本区间均保留；缺失值不以均线替代。'}


def fetch_trading_observations(config):
    import pt
    positions = [p for p in validate_config(config).positions if is_reference(p)]
    quotes, error = pt.fetch_quotes(positions, 'auto')
    result = []
    for position in positions:
        quote = quotes.get(position.symbol, {})
        stamp = quote.get('quote_time')
        if not stamp:
            continue
        observed = datetime.fromisoformat(stamp)
        basis = 'close' if observed.time().hour >= 15 else 'intraday'
        for metric, field in (('price', 'price'), ('turnover', 'amount'), ('bid', 'bid'), ('ask', 'ask')):
            value = quote.get(field)
            if value is None or (metric != 'turnover' and value <= 0):
                continue
            result.append({'entity_type': 'etf', 'entity_id': position.symbol,
                'as_of': observed.date().isoformat(), 'observed_at': stamp,
                'metric': metric, 'value': str(value), 'currency': 'CNY', 'frequency': 'daily',
                'source': quote.get('provider') or 'unknown', 'basis': basis})
    if not result:
        raise ValueError('没有带可核对时间的交易行情：' + (error or '数据为空'))
    return result, error


def main(argv=None):
    parser = argparse.ArgumentParser(description='红利/价值估值参考、交易成本和成分重合分析')
    parser.add_argument('--config', type=Path, default=Path('portfolio.json'))
    parser.add_argument('--file', type=Path, default=Path('data/valuation.jsonl'))
    parser.add_argument('--holdings-file', type=Path, default=Path('data/holdings.jsonl'))
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('import', 'holdings-import'):
        command = sub.add_parser(name, help='导入注明来源的 CSV；默认预览')
        command.add_argument('csv', type=Path)
        command.add_argument('--mapping', type=Path)
        command.add_argument('--apply', action='store_true')
    fetch = sub.add_parser('fetch', help='抓取带时间的 ETF 价格/成交额/买卖报价，不推测指数估值')
    fetch.add_argument('--apply', action='store_true')
    report = sub.add_parser('report', help='输出估值与成分重合报告')
    report.add_argument('--as-of', default=today())
    report.add_argument('--years', type=int, default=5)
    report.add_argument('--min-samples', type=int, default=60)
    report.add_argument('--out', type=Path)
    args = parser.parse_args(argv)
    try:
        config = read_json(args.config)
        cfg = validate_config(config)
        args.file = data_path(args.file, cfg.account_id, default='data/valuation.jsonl', config_path=args.config)
        args.holdings_file = data_path(args.holdings_file, cfg.account_id, default='data/holdings.jsonl', config_path=args.config)
        if args.command in ('import', 'holdings-import'):
            rows = read_source_csv(args.csv, read_json(args.mapping) if args.mapping else None)
            function = import_holdings if args.command == 'holdings-import' else append_observations
            result = function(args.holdings_file if args.command == 'holdings-import' else args.file, rows, apply=args.apply)
        elif args.command == 'fetch':
            rows, error = fetch_trading_observations(config)
            result = append_observations(args.file, rows, apply=args.apply)
            result['行情提示'] = error
        else:
            result = build_report(config, [normalize_observation(r) for r in load_lines(args.file)], load_lines(args.holdings_file), args.as_of, years=args.years, minimum=args.min_samples)
            if args.out:
                record_store.write_derived(args.out, json.dumps(json_safe(result), ensure_ascii=False, indent=2).encode(), sources=[args.file, args.holdings_file, args.config])
        print(json.dumps(json_safe(result), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, KeyError) as exc:
        print(f'[ERROR] {exc}')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
