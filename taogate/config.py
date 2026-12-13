"""Configuration: environment first, defaults second, one place to see what was loaded.

Defaults describe the simulator, so a fresh clone runs with no env file at all. Going live means
changing four values (network, asset, payTo, facilitator URL) — not editing code.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import x402
from .errors import ConfigError
from .miners import MinerSpec, SubnetSpec, arithmetic_reference, classify_reference, default_subnets
from .router import RouterConfig

_REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_NETWORK = "sim:local"
DEFAULT_ASSET = "USDC.SIM"
DEFAULT_PAY_TO = "sim:taogate-treasury"
DEFAULT_PORT = 8402


@dataclass
class GatewayConfig:
    mode: str = "simulator"
    network: str = DEFAULT_NETWORK
    asset: str = DEFAULT_ASSET
    pay_to: str = DEFAULT_PAY_TO
    decimals: int = 6
    scheme: str = "exact"
    max_timeout_seconds: int = 300
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    data_dir: Path = field(default_factory=lambda: _REPO_ROOT / "data")
    web_dir: Path = field(default_factory=lambda: _REPO_ROOT / "web")
    split_bps: int = 9000
    pay_min: float = 0.75
    route_min: float = 0.60
    latency_budget_ms: float = 800.0
    max_attempts: int = 3
    facilitator_url: str | None = None
    subnets: tuple[SubnetSpec, ...] = field(default_factory=default_subnets)
    brand: str = "Make A Rich"

    # ------------------------------------------------------------------ paths

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "ledger.jsonl"

    @property
    def wallet_store_path(self) -> Path:
        return self.data_dir / "simulator.json"

    @property
    def router_config(self) -> RouterConfig:
        return RouterConfig(route_min=self.route_min)

    def subnet(self, netuid: int) -> SubnetSpec:
        for subnet in self.subnets:
            if subnet.netuid == netuid:
                return subnet
        raise ConfigError(f"subnet {netuid} is not configured")

    def usd_price(self, subnet: SubnetSpec) -> str:
        return x402.usd(x402.to_atomic(subnet.price_usd, self.decimals), self.decimals)


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_config(overrides: dict[str, Any] | None = None, *, environ: dict[str, str] | None = None) -> GatewayConfig:
    overrides = dict(overrides or {})
    env = dict(os.environ) if environ is None else dict(environ)

    def pick(name: str, default: Any = None) -> Any:
        if name in overrides and overrides[name] is not None:
            return overrides[name]
        if name in env and env[name] != "":
            return env[name]
        return default

    config = GatewayConfig()
    config.mode = str(pick("TAOGATE_MODE", config.mode))
    config.network = str(pick("TAOGATE_NETWORK", config.network))
    config.asset = str(pick("TAOGATE_ASSET", config.asset))
    config.pay_to = str(pick("TAOGATE_PAY_TO", config.pay_to))
    config.decimals = int(pick("TAOGATE_DECIMALS", config.decimals))
    config.host = str(pick("TAOGATE_HOST", config.host))
    config.port = int(pick("TAOGATE_PORT", config.port))
    config.split_bps = int(pick("TAOGATE_SPLIT_BPS", config.split_bps))
    config.pay_min = float(pick("TAOGATE_PAY_MIN", config.pay_min))
    config.route_min = float(pick("TAOGATE_ROUTE_MIN", config.route_min))
    config.latency_budget_ms = float(pick("TAOGATE_LATENCY_BUDGET_MS", config.latency_budget_ms))
    config.max_attempts = int(pick("TAOGATE_MAX_ATTEMPTS", config.max_attempts))
    config.facilitator_url = pick("TAOGATE_FACILITATOR_URL", None)
    config.data_dir = Path(pick("TAOGATE_DATA_DIR", str(config.data_dir)))
    config.web_dir = Path(pick("TAOGATE_WEB_DIR", str(config.web_dir)))

    mode = str(pick("TAOGATE_MODE", "")).strip().lower()
    if mode == "live" and not config.facilitator_url:
        raise ConfigError(
            "TAOGATE_MODE=live needs TAOGATE_FACILITATOR_URL; the simulator is the default on purpose",
            hint="Leave the mode unset for the zero-cost simulator, or point it at a real facilitator.",
        )
    if config.pay_min <= 0 or config.pay_min > 1:
        raise ConfigError("TAOGATE_PAY_MIN must be between 0 and 1")
    if config.route_min < 0 or config.route_min > 1:
        raise ConfigError("TAOGATE_ROUTE_MIN must be between 0 and 1")
    if config.split_bps < 0 or config.split_bps > 10000:
        raise ConfigError("TAOGATE_SPLIT_BPS must be between 0 and 10000")

    config_file = pick("TAOGATE_CONFIG", None)
    if config_file:
        config.subnets = _subnets_from_file(Path(config_file))
    return config


def _subnets_from_file(path: Path) -> tuple[SubnetSpec, ...]:
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config file is not JSON: {exc}") from exc

    references = {"arithmetic": arithmetic_reference, "sentiment": classify_reference, "none": None}
    subnets: list[SubnetSpec] = []
    for raw in payload.get("subnets", []):
        try:
            netuid = int(raw["netuid"])
            reference_key = str(raw.get("reference", "none"))
            if reference_key not in references:
                raise ConfigError(f"subnet {netuid}: unknown reference {reference_key!r}")
            miners = tuple(
                MinerSpec(
                    uid=int(miner["uid"]),
                    kind=str(miner.get("kind", "good")),
                    latency_ms=float(miner.get("latency_ms", 40)),
                    endpoint=miner.get("endpoint"),
                    name=miner.get("name"),
                    weight=float(miner.get("weight", 0.0)),
                    flaky_failures=int(miner.get("flaky_failures", 2)),
                    flaky_then_good=_bool(str(miner.get("flaky_then_good", "")), False),
                )
                for miner in raw.get("miners", [])
            )
            subnets.append(
                SubnetSpec(
                    netuid=netuid,
                    name=str(raw.get("name", f"subnet-{netuid}")),
                    description=str(raw.get("description", "")),
                    price_usd=str(raw.get("price_usd", "0.01")),
                    reference=references[reference_key],
                    miners=miners,
                    simulated=bool(raw.get("simulated", True)),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"config file subnet entry is invalid: {exc}") from exc
    if not subnets:
        raise ConfigError("config file defines no subnets")
    return tuple(subnets)


__all__ = ["GatewayConfig", "load_config", "DEFAULT_NETWORK", "DEFAULT_ASSET", "DEFAULT_PAY_TO", "DEFAULT_PORT"]
