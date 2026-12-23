import { Clock, Zap } from 'lucide-react'

import { formatClockTime } from '../utils/cricket'

const STATUS_LABELS = {
    upcoming: 'Upcoming',
    live: 'Live',
    innings_break: 'Innings Break',
    completed: 'Completed'
}

export default function MatchStatus({ match }) {
    const statusLabel = STATUS_LABELS[match.status] || match.status

    return (
        <div className="match-status-bar">
            <div className="match-status-tags">
                <span className={`match-state-pill match-state-pill--${match.status}`}>
                    {match.status === 'live' && (
                        <span className="live-pulse-dot" aria-hidden="true" />
                    )}
                    <span>{statusLabel}</span>
                </span>

                <span className="meta-pill">Simulated T20</span>
                <span className="meta-pill">Cycle #{match.match_cycle_id}</span>
                <span className="meta-pill">Innings {match.current_innings}</span>

                {match.is_free_hit && (
                    <span className="free-hit-pill" role="status">
                        <Zap size={13} aria-hidden="true" />
                        <span>Free Hit</span>
                    </span>
                )}
            </div>

            <div className="match-updated-at">
                <Clock size={13} aria-hidden="true" />
                <span>Updated {formatClockTime(match.updated_at)}</span>
            </div>
        </div>
    )
}
