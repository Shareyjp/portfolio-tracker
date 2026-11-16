"""Readable daily records, legacy decoding, and recoverable file backups."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import date, datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import warnings
import zlib

DEFAULT_DAILY = "data/daily.jsonl"
PROJECT_ROOT = Path(__file__).resolve().parent


def encode_record(record, path=None):
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                     allow_nan=False)
    if path is not None and Path(path).resolve().suffix == ".jsonl":
        return raw
    return "PTD1:" + base64.urlsafe_b64encode(zlib.compress(raw.encode(), 9)).decode()


def decode_record(line):
    text = line.strip()
    if not text:
        raise ValueError("空行")
    if not text.startswith("{"):
        if text.startswith("PTD1:"):
            text = text[5:]
        text = zlib.decompress(base64.urlsafe_b64decode(text)).decode("utf-8")
    record = json.loads(text)
    if not isinstance(record, dict):
        raise ValueError("记录必须是 JSON 对象")
    return record


def read_entries(path):
    """Keep every revision and its physical line number; never rewrite dates."""
    entries, issues = [], []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = decode_record(line)
            day = record.get("trade_date")
            if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
                raise ValueError("trade_date 必须为 YYYY-MM-DD")
            for field in ("rows", "off_rows"):
                rows = record.get(field, [])
                if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                    raise ValueError(f"{field} 必须为对象列表")
            entries.append((number, record))
        except Exception as exc:
            issues.append(f"{path}:{number}: {exc}")
    return entries, issues


def _revision_key(entry):
    number, record = entry
    try:
        stamp = datetime.fromisoformat(record.get("ts", ""))
        # Historical timestamps without offsets are China local time.
        if stamp.tzinfo is None:
            from datetime import timedelta
            stamp = stamp.replace(tzinfo=timezone(timedelta(hours=8)))
        timestamp = stamp.timestamp()
    except (TypeError, ValueError):
        timestamp = float("-inf")
    # Market backfills must never displace an account snapshot. A correction's
    # authority comes from its timestamp/append order, not its MA field count.
    return (record.get("market_data_only") is not True, timestamp, number)


def select_entries(entries):
    identities = {r.get('account_id', 'default') for _, r in entries}
    if len(identities) > 1:
        raise ValueError('同一日志混有多个账户，请分离账户数据目录')
    selected = {}
    for entry in entries:
        day = entry[1]["trade_date"]
        if day not in selected or _revision_key(entry) > _revision_key(selected[day]):
            selected[day] = entry
    return [selected[day] for day in sorted(selected)]


def load_records(path):
    entries, issues = read_entries(path)
    if issues:
        warnings.warn("收盘记录存在损坏，已跳过：" + "; ".join(issues), RuntimeWarning,
                      stacklevel=2)
    return [record for _, record in select_entries(entries)]


@contextmanager
def record_lock(path):
    """Shared by close/backfill; a stable sidecar also covers atomic replacement."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name("." + path.name + ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def append_record(path, record, *, force=False):
    path = Path(path).resolve()
    legacy = path.with_name(".pt_daily.dat")
    if path.name == "daily.jsonl" and legacy.is_file() and not legacy.is_symlink():
        raise ValueError("发现旧收盘日志，请先运行 record_tools.py organize --apply 迁移，避免拆分历史记录")
    # Validate before creating/writing anything.
    day = record.get("trade_date")
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("trade_date 必须为 YYYY-MM-DD")
    line = encode_record(record, path).encode("utf-8")
    with record_lock(path):
        if path.exists():
            entries, issues = read_entries(path)
            if issues:
                raise ValueError("先修复损坏记录再追加：" + "; ".join(issues))
            if any(r.get('account_id', 'default') != record.get('account_id', 'default') for _, r in entries):
                raise ValueError('日志属于其他账户，拒绝混写')
            if not force and any(r["trade_date"] == day for _, r in entries):
                return False
        with path.open("ab+") as handle:
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
            handle.write(line + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    return True


def backup_file(path, reason, *, root=None):
    path = Path(path).resolve()
    root = Path(root).resolve() if root is not None else PROJECT_ROOT
    if not path.is_relative_to(root):
        root = path.parent
    relative = path.relative_to(root)
    reason = re.sub(r"[^a-zA-Z0-9_-]", "_", reason)
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    target = root / "backups" / f"{stamp}_{reason}" / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents accidental replacement of any prior backup.
    with target.open("xb") as output, path.open("rb") as source:
        shutil.copyfileobj(source, output)
    shutil.copystat(path, target)
    return target


def atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def finite_number(value):
    try:
        return value is not None and not isinstance(value, bool) and math.isfinite(float(value))
    except (ValueError, TypeError):
        return False


def account_issues(record):
    if record.get("market_data_only") is True:
        return ["仅市场行情，缺少历史账户快照"]
    issues = []
    if not all(finite_number(record.get(k)) for k in ("cash", "total_value")):
        issues.append("现金或场内总资产缺失")
    if "rows" not in record:
        issues.append("场内明细缺失")
    for row in record.get("rows", []):
        if not finite_number(row.get("shares")):
            issues.append(f"{row.get('symbol', '?')}份额缺失")
        elif float(row["shares"]) != 0 and (
            not finite_number(row.get("price")) or float(row["price"]) <= 0
        ):
            issues.append(f"{row.get('symbol', '?')}持仓价格缺失")
    return issues


def require_account(records, account_id):
    if any(r.get('account_id', 'default') != account_id for r in records):
        raise ValueError('记录账户与当前配置不一致，请使用独立数据目录')


def write_derived(path, payload, *, sources=()):
    path = Path(path).resolve()
    if path in {Path(source).resolve() for source in sources}:
        raise ValueError('导出路径与源文件相同，拒绝覆盖')
    atomic_write(path, payload)
