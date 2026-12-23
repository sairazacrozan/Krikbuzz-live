import random

from app.models.ball import ExtraType
from app.simulation.rules import DeliveryOutcome

_NORMAL_OUTCOMES: tuple[tuple[DeliveryOutcome, float], ...] = (
    (DeliveryOutcome(runs_off_bat=0), 34.0),
    (DeliveryOutcome(runs_off_bat=1), 30.0),
    (DeliveryOutcome(runs_off_bat=2), 9.0),
    (DeliveryOutcome(runs_off_bat=3), 1.5),
    (DeliveryOutcome(runs_off_bat=4), 10.5),
    (DeliveryOutcome(runs_off_bat=6), 4.5),
    (DeliveryOutcome(is_wicket=True, wicket_type="caught"), 2.4),
    (DeliveryOutcome(is_wicket=True, wicket_type="bowled"), 1.2),
    (DeliveryOutcome(is_wicket=True, wicket_type="lbw"), 0.8),
    (DeliveryOutcome(is_wicket=True, wicket_type="run_out"), 0.4),
    (DeliveryOutcome(is_wicket=True, wicket_type="stumped"), 0.2),
    (DeliveryOutcome(extra_runs=1, extra_type=ExtraType.WIDE, is_legal_delivery=False), 2.5),
    (DeliveryOutcome(extra_runs=1, extra_type=ExtraType.NO_BALL, is_legal_delivery=False), 0.8),
    (DeliveryOutcome(runs_off_bat=4, extra_runs=1, extra_type=ExtraType.NO_BALL, is_legal_delivery=False), 0.2),
    (DeliveryOutcome(extra_runs=1, extra_type=ExtraType.LEG_BYE), 1.3),
    (DeliveryOutcome(extra_runs=1, extra_type=ExtraType.BYE), 0.7),
)

_FREE_HIT_OUTCOMES: tuple[tuple[DeliveryOutcome, float], ...] = tuple(
    (outcome, weight)
    for outcome, weight in _NORMAL_OUTCOMES
    if not outcome.is_wicket
)


def generate_random_delivery_outcome(
    is_free_hit: bool = False,
    rng: random.Random | None = None,
) -> DeliveryOutcome:
    """Sample a realistic T20 delivery outcome while respecting free-hit rules."""
    chooser = rng if rng is not None else random
    table = _FREE_HIT_OUTCOMES if is_free_hit else _NORMAL_OUTCOMES
    outcomes = [item[0] for item in table]
    weights = [item[1] for item in table]
    return chooser.choices(outcomes, weights=weights, k=1)[0]
