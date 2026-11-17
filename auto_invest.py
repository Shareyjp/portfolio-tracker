"""Estimated scheduled additions with exact-date confirmed-NAV reconciliation."""
from __future__ import annotations

from datetime import date
import json
import math
from pathlib import Path

import record_store


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _save(path, original, raw, reason):
    with record_store.record_lock(path):
        if path.read_bytes() != original:
            raise ValueError('账户在定投校正期间发生变化，请重试')
        record_store.backup_file(path, reason)
        if path.read_bytes() != original:
            raise ValueError('账户在备份期间发生变化，请重试')
        record_store.atomic_write(
            path, (json.dumps(raw, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
        )


def _state(item):
    return {'shares': _number(item.get('shares')), 'cost': _number(item.get('cost'))}


def _state_matches(item):
    history = item.get('_auto_add_history', [])
    if not any(isinstance(entry, dict) and entry.get('status') == 'pending' for entry in history):
        return True
    expected = item.get('_auto_add_expected')
    if not isinstance(expected, dict):
        return True
    current = _state(item)
    return all(current[key] == expected.get(key) for key in current)


def pending_codes(path):
    raw = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if '_ledger' in raw:
        return []
    codes = set()
    for item in raw.get('off_positions', []):
        if not isinstance(item, dict):
            continue
        code = str(item.get('code') or '').strip()
        if len(code) != 6 or not code.isdigit():
            continue
        history = item.get('_auto_add_history', [])
        if isinstance(history, list) and any(
                isinstance(entry, dict) and entry.get('status') == 'pending'
                for entry in history):
            codes.add(code)
    return sorted(codes)


def apply_estimates(path, trade_date, candidates, timestamp, *, expected_bytes=None):
    path = Path(path)
    if date.fromisoformat(trade_date).isoformat() != trade_date:
        raise ValueError('定投日期必须为 YYYY-MM-DD')
    original = path.read_bytes()
    if expected_bytes is not None and original != expected_bytes:
        raise ValueError('账户在获取行情期间发生变化，本次未暂记定投，请重试')
    raw = json.loads(original.decode('utf-8-sig'))
    if '_ledger' in raw:
        return [], ['账户已启用真实账本，跳过估值暂记；请按实际成交录入流水']
    by_symbol = {candidate['symbol']: candidate for candidate in candidates}
    done, warnings, changed = [], [], False

    for item in raw.get('off_positions', []):
        if not isinstance(item, dict):
            continue
        code = str(item.get('code') or '').strip()
        symbol = f'OF{code}'
        candidate = by_symbol.get(symbol)
        if candidate is None:
            continue
        history = item.get('_auto_add_history', [])
        if not isinstance(history, list):
            warnings.append(f'{symbol} 定投历史格式异常，跳过')
            continue
        if any(isinstance(entry, dict) and entry.get('trade_date') == trade_date
               for entry in history):
            continue
        if str(item.get('_last_auto_add_trade_date') or '').strip() == trade_date:
            continue
        if str(item.get('_last_auto_add_trade_date') or '') > trade_date:
            warnings.append(f'{symbol} 日期早于已有定投记录，未重复补记')
            continue
        if not _state_matches(item):
            warnings.append(f'{symbol} 份额或成本已被手动修改，暂记与校正暂停，请核对')
            continue

        amount = _number(candidate.get('amount'))
        amount = round(amount, 2) if amount is not None else None
        quote = candidate.get('quote') or {}
        price = _number(quote.get('price'))
        used_preclose = price is None or price <= 0
        if price is None or price <= 0:
            price = _number(quote.get('preclose'))
        if amount is None or amount <= 0:
            continue
        if price is None or price <= 0:
            warnings.append(f'{symbol} 无可用估值，定投暂未记入')
            continue

        old_shares = _number(item.get('shares', 0))
        if old_shares is None or old_shares < 0:
            warnings.append(f'{symbol} 当前份额无效，未暂记')
            continue
        old_cost = _number(item.get('cost'))
        added_shares = round(amount / price, 4)
        if not math.isfinite(added_shares) or added_shares <= 0:
            warnings.append(f'{symbol} 估算份额无效，未暂记')
            continue
        new_shares = round(old_shares + added_shares, 4)
        if old_cost is not None and old_shares > 0:
            new_cost = (old_cost * old_shares + amount) / new_shares
        elif old_shares <= 0:
            new_cost = amount / new_shares
        else:
            new_cost = None

        source = str(quote.get('price_source') or 'estimate')
        nav_date = str(quote.get('nav_date') or quote.get('jzrq') or '').strip() or None
        confirmed = not used_preclose and source.startswith('nav') and nav_date == trade_date
        entry = {
            'mode': 'scheduled_simulation',
            'trade_date': trade_date,
            'amount': round(amount, 2),
            'estimate_price': price,
            'estimate_shares': added_shares,
            'price_source': source,
            'estimate_nav_date': nav_date,
            'estimate_time': quote.get('estimate_time'),
            'used_preclose': used_preclose,
            'status': 'confirmed' if confirmed else 'pending',
            'created_at': timestamp,
        }
        if confirmed:
            entry.update(confirmed_nav=price, confirmed_shares=added_shares,
                         corrected_at=timestamp)
        history.append(entry)
        item['_auto_add_history'] = history
        item['shares'] = new_shares
        if new_cost is not None:
            item['cost'] = round(new_cost, 8)
        item['_last_auto_add_trade_date'] = trade_date
        item['_last_auto_add_amount'] = round(amount, 2)
        item['_last_auto_add_price'] = round(price, 4)
        item['_last_auto_add_ts'] = timestamp
        item['_auto_add_expected'] = _state(item)
        changed = True
        state = '确认净值模拟记入' if confirmed else '估值暂记，等待确认净值校正'
        done.append(f'{symbol} {state} 金额={amount:.2f} 价格={price:.4f} '
                    f'份额={old_shares:.4f}->{new_shares:.4f}')

    if changed:
        _save(path, original, raw, 'before_auto_add_estimate')
    return done, warnings


def reconcile_confirmed(path, histories, timestamp):
    path = Path(path)
    original = path.read_bytes()
    raw = json.loads(original.decode('utf-8-sig'))
    if '_ledger' in raw:
        return [], [], None
    corrected, waiting, changed = [], [], False

    for item in raw.get('off_positions', []):
        if not isinstance(item, dict):
            continue
        code = str(item.get('code') or '').strip()
        symbol = f'OF{code}'
        history = item.get('_auto_add_history', [])
        if not isinstance(history, list):
            continue
        if not _state_matches(item):
            if any(isinstance(entry, dict) and entry.get('status') == 'pending' for entry in history):
                waiting.append(f'{symbol} 份额或成本已被手动修改，未校正，请核对')
            continue
        nav_by_date = dict(histories.get(symbol) or [])
        for entry in history:
            if not isinstance(entry, dict) or entry.get('status') != 'pending':
                continue
            trade_date = str(entry.get('trade_date') or '')
            nav = _number(nav_by_date.get(trade_date))
            if nav is None or nav <= 0:
                waiting.append(f'{symbol} {trade_date} 确认净值尚未发布，暂记份额保留')
                continue
            amount = _number(entry.get('amount'))
            estimated = _number(entry.get('estimate_shares'))
            if amount is None or estimated is None or amount <= 0 or estimated <= 0:
                waiting.append(f'{symbol} {trade_date} 暂记数据不完整，未校正')
                continue

            actual = round(amount / nav, 4)
            if not math.isfinite(actual) or actual <= 0:
                waiting.append(f'{symbol} {trade_date} 确认净值换算份额异常，未校正')
                continue
            delta = round(actual - estimated, 4)
            old_shares = _number(item.get('shares'))
            if old_shares is None or old_shares < 0:
                waiting.append(f'{symbol} 当前份额无效，未校正')
                continue
            new_shares = round(old_shares + delta, 4)
            if new_shares < 0:
                waiting.append(f'{symbol} {trade_date} 校正份额异常，未写入')
                continue
            old_cost = _number(item.get('cost'))
            basis = old_shares * old_cost if old_cost is not None else None
            item['shares'] = new_shares
            if basis is not None and new_shares > 0:
                item['cost'] = round(basis / new_shares, 8)
            elif new_shares == 0:
                item['cost'] = None

            entry.update(status='confirmed', confirmed_nav=nav,
                         confirmed_shares=actual, share_correction=delta,
                         corrected_at=timestamp)
            item['_auto_add_expected'] = _state(item)
            corrected.append(f'{symbol} {trade_date} 确认净值={nav:.4f} '
                             f'份额校正={delta:+.4f}')
            changed = True

    if changed:
        _save(path, original, raw, 'before_auto_add_nav_correction')
    return corrected, waiting, None
