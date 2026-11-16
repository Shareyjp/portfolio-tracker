"""Validated account input shared by quotes, records and confirmed bookkeeping."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import Optional

DEFAULT_REFERENCE_SYMBOLS = frozenset({'SH512890', 'SZ159263', 'SH515180', 'SH561580'})


@dataclass(frozen=True)
class Position:
    exchange: str
    code: str
    shares: float
    cost: Optional[float] = None
    name: Optional[str] = None
    reference: Optional[bool] = None

    @property
    def symbol(self):
        return f'{self.exchange.upper()}{self.code}'


@dataclass(frozen=True)
class OffPosition:
    code: str
    shares: float
    cost: Optional[float] = None
    name: Optional[str] = None

    @property
    def symbol(self):
        return f'OF{self.code}'


@dataclass(frozen=True)
class PortfolioConfig:
    cash: float
    positions: list[Position]
    off_positions: list[OffPosition]
    account_id: str = 'default'


def read_json(path):
    with Path(path).open(encoding='utf-8-sig') as handle:
        return json.load(handle)


def nonnegative(value, field, *, optional=False):
    if optional and value in (None, '', 'null'):
        return None
    if isinstance(value, bool) or value is None:
        raise ValueError(f'{field} 必须是非负有限数值')
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise ValueError(f'{field} 必须是非负有限数值') from None
    if not math.isfinite(result) or result < 0:
        raise ValueError(f'{field} 必须是非负有限数值')
    return result


def validate_config(raw):
    if not isinstance(raw, dict):
        raise ValueError('账户配置必须是 JSON 对象')
    identity = raw.get('account_id', 'default')
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', identity):
        raise ValueError('account_id 必须为 1–64 位字母、数字、下划线或连字符')
    cash = nonnegative(raw.get('cash', 0), 'cash')
    groups = []
    seen = set()
    for key in ('positions', 'off_positions'):
        items = raw.get(key, [])
        if not isinstance(items, list):
            raise ValueError(f'{key} 必须为数组')
        positions = []
        for number, item in enumerate(items, 1):
            label = f'{key}[{number}]'
            if not isinstance(item, dict):
                raise ValueError(f'{label} 必须为对象')
            code = item.get('code', '')
            exchange = 'OF' if key == 'off_positions' else item.get('exchange', '')
            if not isinstance(code, str) or not isinstance(exchange, str):
                raise ValueError(f'{label} 代码和交易所必须为字符串，代码需保留前导零')
            exchange = exchange.upper()
            if not re.fullmatch(r'[0-9]{6}', code) or exchange not in ('SH', 'SZ', 'OF') or (key == 'positions' and exchange == 'OF'):
                raise ValueError(f'{label} 代码或交易所无效')
            symbol = exchange + code
            if symbol in seen:
                raise ValueError(f'重复持仓代码：{symbol}')
            seen.add(symbol)
            if item.get('index_id') is not None and (not isinstance(item['index_id'], str) or not re.fullmatch(r'[A-Za-z0-9_.:-]+', item['index_id'])):
                raise ValueError(f'{label}.index_id 必须是有效的指数标识')
            shares = nonnegative(item.get('shares', 0), f'{label}.shares')
            cost = nonnegative(item.get('cost'), f'{label}.cost', optional=True)
            name = item.get('name')
            if name is not None and not isinstance(name, str):
                raise ValueError(f'{label}.name 必须为字符串')
            for amount in ('daily_add', 'weekly_add'):
                nonnegative(item.get(amount, 0), f'{label}.{amount}')
            if key == 'positions':
                reference = item.get('reference')
                if reference is not None and not isinstance(reference, bool):
                    raise ValueError(f'{label}.reference 必须为 true/false')
                positions.append(Position(exchange, code, shares, cost, name, reference))
            else:
                positions.append(OffPosition(code, shares, cost, name))
        groups.append(positions)
    return PortfolioConfig(cash, *groups, account_id=identity)


def load_config(path):
    return validate_config(read_json(path))


def is_reference(position):
    return position.reference if position.reference is not None else position.symbol in DEFAULT_REFERENCE_SYMBOLS


def data_path(path, account_id, *, default='data/daily.jsonl', config_path=None):
    """Keep legacy default paths; explicitly named accounts get separate data."""
    path = Path(path)
    if path == Path(default):
        if account_id != 'default':
            path = Path('data/accounts') / account_id / path.name
        if config_path is not None:
            path = Path(config_path).expanduser().resolve().parent / path
    return path
