from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class RoutingFairnessMediator:
    """Favor less-used routes with comparable observed service."""

    max_score_loss: float = 0.05

    def __post_init__(self):
        if not 0 <= self.max_score_loss < 1:
            raise ValueError("Maximum score loss must be in [0, 1)")

    def select_route(self, proposed, service_scores, selections, eligible_routes):
        proposed_score = service_scores[proposed]
        if not isfinite(proposed_score) or proposed_score <= 0:
            return proposed
        minimum_score = proposed_score * (1 - self.max_score_loss)
        alternatives = (
            route for route in eligible_routes
            if 0 < selections[route] < selections[proposed]
            and isfinite(service_scores[route]) and service_scores[route] >= minimum_score
        )
        return min(alternatives, key=lambda route: (selections[route], -service_scores[route], route),
                   default=proposed)
