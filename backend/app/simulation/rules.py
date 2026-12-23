from dataclasses import dataclass

from app.models.ball import Ball, ExtraType
from app.models.match import Match, MatchStatus
from app.simulation.rosters import get_team_roster

MAX_OVERS = 20
BALLS_PER_OVER = 6
MAX_LEGAL_BALLS = MAX_OVERS * BALLS_PER_OVER
MAX_WICKETS = 10

ORDINARY_DISMISSALS = frozenset({"bowled", "caught", "lbw", "stumped", "hit_wicket"})
VALID_WICKET_TYPES = ORDINARY_DISMISSALS | frozenset({"run_out"})


@dataclass(frozen=True)
class DeliveryOutcome:
    """Immutable representation of a single cricket delivery outcome."""

    runs_off_bat: int = 0
    extra_runs: int = 0
    extra_type: ExtraType | None = None
    is_wicket: bool = False
    wicket_type: str | None = None
    is_legal_delivery: bool = True


def format_overs(legal_balls: int) -> str:
    """Format legal deliveries as cricket overs string (e.g. 19 -> '3.1')."""
    if legal_balls < 0:
        raise ValueError("legal_balls must be non-negative")
    return f"{legal_balls // BALLS_PER_OVER}.{legal_balls % BALLS_PER_OVER}"


def calculate_current_run_rate(runs: int, legal_balls: int) -> float:
    """Compute current run rate as runs * 6 / legal_balls, returning 0.0 at 0 balls."""
    if legal_balls <= 0:
        return 0.0
    return (runs * BALLS_PER_OVER) / legal_balls


def calculate_required_run_rate(
    target_score: int | None,
    current_runs: int,
    legal_balls: int,
    max_legal_balls: int = MAX_LEGAL_BALLS,
) -> float | None:
    """Compute required run rate during a chase, handling 0 remaining deliveries safely."""
    if target_score is None:
        return None

    runs_remaining = max(0, target_score - current_runs)
    if runs_remaining == 0:
        return 0.0

    balls_remaining = max(0, max_legal_balls - legal_balls)
    if balls_remaining == 0:
        return None

    return (runs_remaining * BALLS_PER_OVER) / balls_remaining


def validate_delivery_outcome(outcome: DeliveryOutcome, is_free_hit: bool) -> None:
    """Reject impossible cricket delivery combinations before persistence."""
    if outcome.runs_off_bat < 0 or outcome.extra_runs < 0:
        raise ValueError("Runs cannot be negative")

    if outcome.extra_type is None:
        if outcome.extra_runs != 0:
            raise ValueError("extra_runs must be 0 when extra_type is None")
        if not outcome.is_legal_delivery:
            raise ValueError("A normal delivery without wide/no-ball must be legal")
    elif outcome.extra_type == ExtraType.WIDE:
        if outcome.extra_runs < 1:
            raise ValueError("A wide must award at least 1 extra run")
        if outcome.runs_off_bat != 0:
            raise ValueError("runs_off_bat must be 0 on a wide")
        if outcome.is_legal_delivery:
            raise ValueError("A wide does not count as a legal delivery")
    elif outcome.extra_type == ExtraType.NO_BALL:
        if outcome.extra_runs < 1:
            raise ValueError("A no-ball must award at least 1 extra run")
        if outcome.is_legal_delivery:
            raise ValueError("A no-ball does not count as a legal delivery")
    elif outcome.extra_type in (ExtraType.BYE, ExtraType.LEG_BYE):
        if outcome.extra_runs < 1:
            raise ValueError("Byes and leg-byes must award at least 1 extra run")
        if outcome.runs_off_bat != 0:
            raise ValueError("runs_off_bat must be 0 on byes/leg-byes")
        if not outcome.is_legal_delivery:
            raise ValueError("Byes and leg-byes count as legal deliveries")

    if outcome.is_wicket:
        if outcome.wicket_type not in VALID_WICKET_TYPES:
            raise ValueError(f"Invalid wicket_type: {outcome.wicket_type}")
        if outcome.wicket_type in ORDINARY_DISMISSALS:
            if outcome.extra_type in (ExtraType.WIDE, ExtraType.NO_BALL):
                raise ValueError("Ordinary dismissals cannot occur on a wide or no-ball")
            if is_free_hit:
                raise ValueError("Ordinary dismissals cannot occur on a free-hit delivery")
    elif outcome.wicket_type is not None:
        raise ValueError("wicket_type must be None when is_wicket is False")


def reset_innings_players(match: Match) -> None:
    """Initialize opening batters and opening bowler for the active innings."""
    batting_roster = get_team_roster(match.batting_team)
    bowling_roster = get_team_roster(match.bowling_team)

    match.striker_name = batting_roster.batters[0]
    match.non_striker_name = batting_roster.batters[1]
    match.next_batter_index = 2
    match.bowler_index = 0
    match.current_bowler_name = bowling_roster.bowlers[0]
    match.is_free_hit = False


def ensure_innings_players(match: Match) -> None:
    """Backfill persistent player state if any field is unset on an existing match."""
    batting_roster = get_team_roster(match.batting_team)
    bowling_roster = get_team_roster(match.bowling_team)

    if not match.striker_name:
        match.striker_name = batting_roster.batters[0]
    if not match.non_striker_name:
        match.non_striker_name = batting_roster.batters[1]
    if not match.current_bowler_name:
        match.current_bowler_name = bowling_roster.bowlers[
            match.bowler_index % len(bowling_roster.bowlers)
        ]


def start_new_match_cycle(match: Match) -> None:
    """Advance match_cycle_id and reset innings state while preserving latest_seq."""
    match.match_cycle_id += 1
    match.status = MatchStatus.LIVE
    match.current_innings = 1
    match.batting_team = match.team_a_short
    match.bowling_team = match.team_b_short
    match.runs = 0
    match.wickets = 0
    match.legal_balls = 0
    match.first_innings_total = None
    match.target_score = None
    match.result = None
    reset_innings_players(match)


def _should_rotate_strike_from_runs(outcome: DeliveryOutcome) -> bool:
    """Determine whether runs scored on the delivery swap striker and non-striker."""
    if outcome.extra_type in (None, ExtraType.NO_BALL):
        return outcome.runs_off_bat % 2 == 1
    if outcome.extra_type in (ExtraType.BYE, ExtraType.LEG_BYE):
        return outcome.extra_runs % 2 == 1
    # On wides, 1 wide means 0 running crossings; extra_runs - 1 gives completed runs.
    return (outcome.extra_runs - 1) % 2 == 1


def _handle_innings_or_match_completion(match: Match) -> bool:
    """Transition Match after innings/match completion; returns True if innings ended."""
    if match.current_innings == 1:
        if match.legal_balls < MAX_LEGAL_BALLS and match.wickets < MAX_WICKETS:
            return False

        match.first_innings_total = match.runs
        match.target_score = match.runs + 1
        match.current_innings = 2
        match.batting_team, match.bowling_team = match.bowling_team, match.batting_team
        match.runs = 0
        match.wickets = 0
        match.legal_balls = 0
        reset_innings_players(match)
        return True

    if match.target_score is not None and match.runs >= match.target_score:
        wickets_remaining = MAX_WICKETS - match.wickets
        unit = "wicket" if wickets_remaining == 1 else "wickets"
        match.status = MatchStatus.COMPLETED
        match.result = f"{match.batting_team} won by {wickets_remaining} {unit}"
        match.is_free_hit = False
        return True

    if match.legal_balls < MAX_LEGAL_BALLS and match.wickets < MAX_WICKETS:
        return False

    first_total = (
        match.first_innings_total
        if match.first_innings_total is not None
        else (match.target_score - 1 if match.target_score is not None else 0)
    )
    match.status = MatchStatus.COMPLETED
    match.is_free_hit = False

    if match.runs == first_total:
        match.result = "Match tied"
    else:
        margin = first_total - match.runs
        unit = "run" if margin == 1 else "runs"
        match.result = f"{match.bowling_team} won by {margin} {unit}"

    return True


def apply_delivery_to_match(match: Match, outcome: DeliveryOutcome) -> Ball:
    """Apply a validated delivery to Match and return the persisted Ball record."""
    if match.status == MatchStatus.COMPLETED:
        raise ValueError("Cannot apply delivery to a completed match; start a new cycle first")

    validate_delivery_outcome(outcome, match.is_free_hit)
    ensure_innings_players(match)

    match.status = MatchStatus.LIVE
    innings_snapshot = match.current_innings
    over_number = match.legal_balls // BALLS_PER_OVER
    ball_in_over = (match.legal_balls % BALLS_PER_OVER) + 1
    batter = match.striker_name
    bowler = match.current_bowler_name

    total_runs = outcome.runs_off_bat + outcome.extra_runs
    match.runs += total_runs

    if outcome.is_legal_delivery:
        match.legal_balls += 1

    dismissed_player: str | None = None
    if outcome.is_wicket:
        dismissed_player = batter
        match.wickets += 1

    seq = match.latest_seq + 1
    match.latest_seq = seq

    # Capture scoreboard snapshot for this innings before any innings-transition reset.
    ball = Ball(
        match_id=match.id,
        seq=seq,
        match_cycle_id=match.match_cycle_id,
        innings=innings_snapshot,
        over_number=over_number,
        ball_in_over=ball_in_over,
        batter=batter,
        bowler=bowler,
        runs_off_bat=outcome.runs_off_bat,
        extra_runs=outcome.extra_runs,
        extra_type=outcome.extra_type,
        total_runs=total_runs,
        is_wicket=outcome.is_wicket,
        wicket_type=outcome.wicket_type,
        dismissed_player=dismissed_player,
        is_legal_delivery=outcome.is_legal_delivery,
        score_runs=match.runs,
        score_wickets=match.wickets,
        score_legal_balls=match.legal_balls,
    )

    if _handle_innings_or_match_completion(match):
        return ball

    batting_roster = get_team_roster(match.batting_team)
    bowling_roster = get_team_roster(match.bowling_team)

    if outcome.is_wicket and match.wickets < MAX_WICKETS:
        match.striker_name = batting_roster.batters[match.next_batter_index]
        match.next_batter_index += 1

    if _should_rotate_strike_from_runs(outcome):
        match.striker_name, match.non_striker_name = (
            match.non_striker_name,
            match.striker_name,
        )

    if outcome.is_legal_delivery and match.legal_balls % BALLS_PER_OVER == 0:
        match.striker_name, match.non_striker_name = (
            match.non_striker_name,
            match.striker_name,
        )
        match.bowler_index = (match.bowler_index + 1) % len(bowling_roster.bowlers)
        match.current_bowler_name = bowling_roster.bowlers[match.bowler_index]

    if outcome.extra_type == ExtraType.NO_BALL:
        match.is_free_hit = True
    elif outcome.is_legal_delivery:
        match.is_free_hit = False

    return ball
