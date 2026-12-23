from dataclasses import dataclass


@dataclass(frozen=True)
class TeamRoster:
    short_code: str
    batters: tuple[str, ...]
    bowlers: tuple[str, ...]


TEAM_ROSTERS: dict[str, TeamRoster] = {
    "KST": TeamRoster(
        short_code="KST",
        batters=(
            "Aarav Sharma",
            "Rohan Verma",
            "Karan Malhotra",
            "Devansh Kulkarni",
            "Siddharth Iyer",
            "Harsh Vardhan",
            "Nikhil Joshi",
            "Pranav Menon",
            "Raghavendra Rao",
            "Ishaan Kapoor",
            "Varun Sengupta",
        ),
        bowlers=(
            "Raghavendra Rao",
            "Ishaan Kapoor",
            "Varun Sengupta",
            "Pranav Menon",
            "Nikhil Joshi",
        ),
    ),
    "CRY": TeamRoster(
        short_code="CRY",
        batters=(
            "Yashwardhan Nair",
            "Kabir Deshmukh",
            "Arjun Subramanian",
            "Tarun Chatterjee",
            "Manav Bansal",
            "Omkar Patil",
            "Vikramaditya Sen",
            "Deepak Chawla",
            "Surya Krishnan",
            "Anirudh Gokhale",
            "Tejas Kulkarni",
        ),
        bowlers=(
            "Vikramaditya Sen",
            "Deepak Chawla",
            "Surya Krishnan",
            "Anirudh Gokhale",
            "Tejas Kulkarni",
        ),
    ),
}


def get_team_roster(team_code: str) -> TeamRoster:
    """Return a known fictional roster or synthesize an 11-player fallback roster."""
    roster = TEAM_ROSTERS.get(team_code)
    if roster is not None:
        return roster

    batters = tuple(f"{team_code} Batter {i}" for i in range(1, 12))
    bowlers = tuple(f"{team_code} Bowler {i}" for i in range(1, 6))
    return TeamRoster(short_code=team_code, batters=batters, bowlers=bowlers)
