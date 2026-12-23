import { getChaseSummary, getTeamFullName } from '../utils/cricket'

export default function TeamScore({ match }) {
    const battingName = getTeamFullName(match, match.batting_team)
    const bowlingName = getTeamFullName(match, match.bowling_team)
    const chase = getChaseSummary(match)

    return (
        <div className="team-score-section">
            <div className="matchup-header">
                <div className="teams-headline">
                    <span className="team-chip team-chip--batting">
                        {match.team_a_name} ({match.team_a_short})
                    </span>
                    <span className="vs-divider">vs</span>
                    <span className="team-chip">
                        {match.team_b_name} ({match.team_b_short})
                    </span>
                </div>
                <p className="simulated-notice">
                    Simulated T20 match · Live ball-by-ball engine
                </p>
            </div>

            <div className="score-grid">
                <div className="primary-score-block">
                    <div className="active-team-row">
                        <span className="batting-tag">Batting</span>
                        <span className="active-team-name">
                            {battingName} ({match.batting_team})
                        </span>
                    </div>

                    <div className="score-readout" aria-label={`Score ${match.runs} for ${match.wickets} in ${match.overs} overs`}>
                        <span className="score-runs-wickets">
                            {match.runs}/{match.wickets}
                        </span>
                        <span className="score-overs">
                            ({match.overs} ov · {match.legal_balls} balls)
                        </span>
                    </div>

                    <div className="bowling-team-row">
                        <span className="muted-label">Bowling:</span>
                        <span>
                            {bowlingName} ({match.bowling_team})
                        </span>
                    </div>
                </div>

                <div className="rate-metrics-grid">
                    <div className="metric-box">
                        <span className="metric-label">CRR</span>
                        <span className="metric-value">
                            {Number(match.current_run_rate ?? 0).toFixed(2)}
                        </span>
                    </div>

                    <div className="metric-box">
                        <span className="metric-label">RRR</span>
                        <span className="metric-value">
                            {match.required_run_rate != null
                                ? Number(match.required_run_rate).toFixed(2)
                                : '—'}
                        </span>
                    </div>

                    <div className="metric-box">
                        <span className="metric-label">1st Innings</span>
                        <span className="metric-value">
                            {match.first_innings_total != null
                                ? match.first_innings_total
                                : '—'}
                        </span>
                    </div>

                    <div className="metric-box">
                        <span className="metric-label">Target</span>
                        <span className="metric-value">
                            {match.target_score != null
                                ? match.target_score
                                : '—'}
                        </span>
                    </div>
                </div>
            </div>

            {chase && (
                <div className="chase-banner" role="status">
                    <strong>{match.batting_team}</strong> needs{' '}
                    <strong>{chase.runsNeeded}</strong>{' '}
                    {chase.runsNeeded === 1 ? 'run' : 'runs'} from{' '}
                    <strong>{chase.ballsRemaining}</strong>{' '}
                    {chase.ballsRemaining === 1 ? 'ball' : 'balls'}
                </div>
            )}

            {match.status === 'completed' && match.result && (
                <div className="result-banner" role="status">
                    Result: <strong>{match.result}</strong>
                </div>
            )}
        </div>
    )
}
