import { memo } from 'react'
import { AlertTriangle, RefreshCw, Trophy } from 'lucide-react'

import MatchStatus from './MatchStatus'
import PlayerInformation from './PlayerInformation'
import TeamScore from './TeamScore'

function LiveScoreboard({
    match,
    loading,
    initialError,
    syncError,
    isStale,
    onRetry
}) {
    if (loading && !match) {
        return (
            <section className="card scoreboard-card" aria-busy="true" aria-label="Loading live scoreboard">
                <div className="skeleton skeleton-bar-sm" />
                <div className="skeleton skeleton-title" />
                <div className="skeleton-grid">
                    <div className="skeleton skeleton-box" />
                    <div className="skeleton skeleton-box" />
                </div>
            </section>
        )
    }

    if (initialError && !match) {
        return (
            <section className="card state-card" role="alert">
                <AlertTriangle size={28} className="state-icon-warn" aria-hidden="true" />
                <h2>Unable to load live match</h2>
                <p className="muted">{initialError}</p>
                <button
                    type="button"
                    className="primary-button inline-action-button"
                    onClick={onRetry}
                >
                    <RefreshCw size={16} aria-hidden="true" />
                    <span>Retry connection</span>
                </button>
            </section>
        )
    }

    if (!match) {
        return (
            <section className="card state-card">
                <Trophy size={28} className="state-icon-accent" aria-hidden="true" />
                <h2>No active matches available</h2>
                <p className="muted">
                    No simulated matches are registered yet. Check again shortly.
                </p>
                <button
                    type="button"
                    className="secondary-button"
                    onClick={onRetry}
                >
                    <RefreshCw size={16} aria-hidden="true" />
                    <span>Refresh matches</span>
                </button>
            </section>
        )
    }

    return (
        <section className="card scoreboard-card" aria-label="Live scoreboard">
            {(syncError || isStale) && (
                <div className="sync-warning-banner" role="status">
                    <span>
                        {syncError
                            ? `${syncError} Showing last received match state.`
                            : 'Live updates delayed. Showing last confirmed score.'}
                    </span>
                    <button
                        type="button"
                        className="retry-chip"
                        onClick={onRetry}
                    >
                        <RefreshCw size={13} aria-hidden="true" />
                        <span>Retry</span>
                    </button>
                </div>
            )}

            <MatchStatus match={match} />
            <TeamScore match={match} />
            <PlayerInformation match={match} />
        </section>
    )
}

export default memo(LiveScoreboard)
