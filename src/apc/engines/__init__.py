"""Phase 4 intelligence engines: opportunity discovery, skill acquisition, experiments,
business optimisation and the daily/weekly scheduler."""
from __future__ import annotations

from apc.engines.experiments import experiment_tools
from apc.engines.opportunity import opportunity_tools
from apc.engines.marketing import marketing_tools
from apc.engines.products import product_tools
from apc.engines.skills import CapabilityEvaluator, skill_tools
from apc.engines.strategy import strategy_tools
from apc.tools.base import ToolSpec
from apc.tools.builtin import builtin_tools


def all_tools(evaluator: CapabilityEvaluator) -> list[ToolSpec]:
    """Every agent tool on the platform. Permissions decide which ones each agent actually gets."""
    return [*builtin_tools(), *opportunity_tools(), *skill_tools(evaluator), *experiment_tools(), *strategy_tools(),
            *product_tools(), *marketing_tools()]
