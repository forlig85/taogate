"""Metering and settlement: who sold what, for how much, and what each miner is owed.

One line per settled call, append-only JSONL, so the money side of a gateway can be audited with
``cat`` and reconciled by anyone. ``payouts()`` splits gross revenue between the miner and the
gateway in basis points; the miner share is floored and the remainder stays with the gateway, so
the shares always add back up to gross — no rounding leak, no phantom cents.
"""

from __future__ import annotations

import csv
import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import x402


@dataclass(frozen=True)
class Entry:
    id: str
    ts: str
    subnet: int
    uid: int
    payer: str
    amount_atomic: str
    asset: str
    network: str
    tx: str
    quality: float
    latency_ms: float
    request_id: str = ""
    subnet_name: str = ""
    attempts: int = 1
    mode: str = "simulator"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def tx_ref(self) -> str:
        """Explorer-ready reference. Simulator digests stay prefixed so they cannot be mistaken."""
        return self.tx


@dataclass
class Payout:
    subnet: int
    uid: int
    calls: int
    gross_atomic: int
    miner_atomic: int
    gateway_atomic: int

    def to_dict(self, decimals: int = 6) -> dict[str, Any]:
        return {
            "subnet": self.subnet,
            "uid": self.uid,
            "calls": self.calls,
            "gross_atomic": str(self.gross_atomic),
            "gross_usd": x402.usd(self.gross_atomic, decimals),
            "miner_atomic": str(self.miner_atomic),
            "miner_usd": x402.usd(self.miner_atomic, decimals),
            "gateway_atomic": str(self.gateway_atomic),
            "gateway_usd": x402.usd(self.gateway_atomic, decimals),
        }


class Ledger:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self._entries: list[Entry] = []
        self._lock = threading.RLock()
        if self.path and self.path.exists():
            self._load()

    # ------------------------------------------------------------------ write

    def _load(self) -> None:
        assert self.path is not None
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                known = {field_name for field_name in Entry.__dataclass_fields__}
                self._entries.append(Entry(**{k: v for k, v in payload.items() if k in known}))

    def record(self, entry: Entry) -> Entry:
        with self._lock:
            self._entries.append(entry)
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
            return entry

    def append(self, **fields: Any) -> Entry:
        entry = Entry(
            id=fields.pop("id", ""),
            ts=fields.pop("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
            **fields,
        )
        return self.record(entry)

    # ------------------------------------------------------------------- read

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def entries(self) -> list[Entry]:
        with self._lock:
            return list(self._entries)

    def recent(self, limit: int = 20) -> list[Entry]:
        with self._lock:
            return list(self._entries[-limit:])[::-1]

    def gross_atomic(self) -> int:
        with self._lock:
            return sum(int(entry.amount_atomic) for entry in self._entries)

    def summary(self, *, decimals: int = 6, limit: int = 20) -> dict[str, Any]:
        with self._lock:
            entries = list(self._entries)
        gross = sum(int(entry.amount_atomic) for entry in entries)
        by_subnet: dict[str, dict[str, Any]] = {}
        by_uid: dict[str, dict[str, Any]] = {}
        by_payer: dict[str, dict[str, Any]] = {}
        for entry in entries:
            for bucket, key in ((by_subnet, str(entry.subnet)), (by_uid, f"{entry.subnet}:{entry.uid}"), (by_payer, entry.payer)):
                row = bucket.setdefault(key, {"calls": 0, "gross_atomic": 0})
                row["calls"] += 1
                row["gross_atomic"] += int(entry.amount_atomic)
        for bucket in (by_subnet, by_uid, by_payer):
            for row in bucket.values():
                row["gross_usd"] = x402.usd(row["gross_atomic"], decimals)
                row["gross_atomic"] = str(row["gross_atomic"])
        return {
            "count": len(entries),
            "gross_atomic": str(gross),
            "gross_usd": x402.usd(gross, decimals),
            "by_subnet": by_subnet,
            "by_miner": by_uid,
            "by_payer": by_payer,
            "recent": [entry.to_dict() for entry in self.recent(limit)],
        }

    def payouts(self, *, split_bps: int = 9000, decimals: int = 6) -> list[dict[str, Any]]:
        """Per-UID settlement. ``split_bps`` is the miner share in basis points (9000 = 90%)."""
        with self._lock:
            entries = list(self._entries)
        grouped: dict[tuple[int, int], Payout] = {}
        for entry in entries:
            key = (entry.subnet, entry.uid)
            payout = grouped.setdefault(
                key, Payout(subnet=entry.subnet, uid=entry.uid, calls=0, gross_atomic=0, miner_atomic=0, gateway_atomic=0)
            )
            amount = int(entry.amount_atomic)
            payout.calls += 1
            payout.gross_atomic += amount
        rows = []
        for payout in grouped.values():
            payout.miner_atomic = payout.gross_atomic * split_bps // 10000
            payout.gateway_atomic = payout.gross_atomic - payout.miner_atomic
            rows.append(payout.to_dict(decimals))
        rows.sort(key=lambda row: (-int(row["gross_atomic"]), row["subnet"], row["uid"]))
        return rows

    # ----------------------------------------------------------------- export

    def export_csv(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fields = list(Entry.__dataclass_fields__)
        with target.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for entry in self.entries():
                writer.writerow(entry.to_dict())
        return target


def split_amounts(gross_atomic: int, split_bps: int = 9000) -> tuple[int, int]:
    """(miner, gateway). The floor stays with the gateway; the two always sum to gross."""
    miner = gross_atomic * split_bps // 10000
    return miner, gross_atomic - miner


__all__ = ["Entry", "Ledger", "Payout", "split_amounts"]
