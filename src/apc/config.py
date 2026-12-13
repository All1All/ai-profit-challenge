"""Central model configuration loader (config/models.yaml).

Model identifiers must never be hardcoded elsewhere in the code base.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "models.yaml"


@dataclass(frozen=True)
class ModelPricing:
    model_id: str
    provider: str
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cache_read_per_mtok: Decimal | None = None
    context: int = 0
    server_side_fallback: bool = False

    def cost(self, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> Decimal:
        """USD cost. Cache writes are billed at 1.25x input (5-minute TTL); cache reads at the
        cache-read price when configured, otherwise 10% of input."""
        m = Decimal(1_000_000)
        read_price = self.cache_read_per_mtok if self.cache_read_per_mtok is not None else self.input_per_mtok / 10
        total = (
            Decimal(input_tokens) * self.input_per_mtok
            + Decimal(cache_write) * self.input_per_mtok * Decimal("1.25")
            + Decimal(cache_read) * read_price
            + Decimal(output_tokens) * self.output_per_mtok
        ) / m
        return total.quantize(Decimal("0.000001"))


@dataclass(frozen=True)
class Route:
    name: str
    model: str
    effort: str
    fallbacks: tuple[str, ...]
    max_tokens: int
    requires_approval: bool = False

    @property
    def chain(self) -> tuple[str, ...]:
        return (self.model, *self.fallbacks)


@dataclass(frozen=True)
class ModelConfig:
    models: dict[str, ModelPricing]
    routes: dict[str, Route]
    task_type_routes: dict[str, str]
    default_daily_cap_usd: Decimal
    manager_daily_cap_usd: Decimal
    providers: dict[str, dict] = field(default_factory=dict)

    def route(self, name: str) -> Route:
        try:
            return self.routes[name]
        except KeyError:
            raise KeyError(f"unknown route {name!r}") from None

    def route_for_task(self, task_type: str) -> Route:
        return self.route(self.task_type_routes.get(task_type, "worker"))

    def pricing(self, model_id: str) -> ModelPricing:
        return self.models[model_id]


def load_config(path: str | os.PathLike | None = None) -> ModelConfig:
    p = Path(path or os.environ.get("APC_MODELS_CONFIG", DEFAULT_CONFIG))
    raw = yaml.safe_load(p.read_text())
    models = {
        mid: ModelPricing(
            model_id=mid,
            provider=m["provider"],
            input_per_mtok=Decimal(str(m["input_per_mtok"])),
            output_per_mtok=Decimal(str(m["output_per_mtok"])),
            cache_read_per_mtok=Decimal(str(m["cache_read_per_mtok"])) if "cache_read_per_mtok" in m else None,
            context=int(m.get("context", 0)),
            server_side_fallback=bool(m.get("server_side_fallback", False)),
        )
        for mid, m in raw["models"].items()
    }
    routes = {
        name: Route(
            name=name,
            model=r["model"],
            effort=r.get("effort", "medium"),
            fallbacks=tuple(r.get("fallbacks", [])),
            max_tokens=int(r.get("max_tokens", 16000)),
            requires_approval=bool(r.get("requires_approval", False)),
        )
        for name, r in raw["routes"].items()
    }
    for r in routes.values():
        for mid in r.chain:
            if mid not in models:
                raise ValueError(f"route {r.name!r} references unknown model {mid!r}")
    for t, rname in raw.get("task_type_routes", {}).items():
        if rname not in routes:
            raise ValueError(f"task type {t!r} maps to unknown route {rname!r}")
    limits = raw.get("limits", {})
    return ModelConfig(
        models=models,
        routes=routes,
        task_type_routes=dict(raw.get("task_type_routes", {})),
        default_daily_cap_usd=Decimal(str(limits.get("default_daily_cap_usd_per_agent", "1.50"))),
        manager_daily_cap_usd=Decimal(str(limits.get("manager_daily_cap_usd", "0.50"))),
        providers=raw.get("providers", {}),
    )
