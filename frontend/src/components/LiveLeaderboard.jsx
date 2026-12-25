import { memo, useMemo } from 'react'
import {
    AlertTriangle,
    ChevronLeft,
    ChevronRight,
    Medal,
    RefreshCw,
    Trophy,
    Users
} from 'lucide-react'

import { formatClockTime } from '../utils/cricket'

function getMedalVariant(rank) {
    if (rank === 1) return 'gold'
    if (rank === 2) return 'silver'
    if (rank === 3) return 'bronze'
    return 'default'
}

function LiveLeaderboard({
    leaderboard,
    personalStats,
    currentUserId,
    currentMatchCycleId,
    selectedCycleId,
    page,
    loading,
    error,
    onSelectCycle,
    onPageChange,
    onRefresh
}) {
    const displayedCycle =
        selectedCycleId ?? leaderboard?.match_cycle_id ?? currentMatchCycleId ?? 1
    const maxCycle = Math.max(1, currentMatchCycleId || 1, displayedCycle || 1)
    const entries = useMemo(
        () => (Array.isArray(leaderboard?.entries) ? leaderboard.entries : []),
        [leaderboard]
    )
    const pagination = leaderboard?.pagination || {
        page,
        page_size: 20,
        total_pages: 0,
        has_next: false,
        has_prev: false
    }

    const cycleOptions = useMemo(() => {
        const items = []
        for (let c = maxCycle; c >= 1; c -= 1) {
            items.push(c)
        }
        return items
    }, [maxCycle])

    const userInDisplayedEntries = entries.some(entry => entry.user_id === currentUserId)
    const showOutOfPageRank =
        Boolean(personalStats) &&
        personalStats.rank != null &&
        personalStats.match_cycle_id === displayedCycle &&
        !userInDisplayedEntries

    return (
        <section
            id="leaderboard-section"
            className="card leaderboard-panel"
            aria-label="Live fan leaderboard"
        >
            <div className="section-header-row">
                <div>
                    <h2 className="section-title">Live Leaderboard</h2>
                    <p className="section-caption">
                        Cycle #{displayedCycle}
                        {displayedCycle === currentMatchCycleId ? ' (Current)' : ' (Historical)'} ·{' '}
                        {leaderboard?.total_participants ?? 0} ranked fans
                    </p>
                </div>

                <div className="leaderboard-actions">
                    <label htmlFor="lb-cycle-select" className="sr-only">
                        Select leaderboard match cycle
                    </label>
                    <select
                        id="lb-cycle-select"
                        className="compact-select"
                        value={selectedCycleId == null ? 'current' : String(selectedCycleId)}
                        onChange={e =>
                            onSelectCycle(e.target.value === 'current' ? null : Number(e.target.value))
                        }
                    >
                        <option value="current">Current Cycle (#{maxCycle})</option>
                        {cycleOptions.map(c => (
                            <option key={c} value={String(c)}>
                                Cycle #{c}
                            </option>
                        ))}
                    </select>

                    <button
                        type="button"
                        className="secondary-button compact-btn"
                        onClick={onRefresh}
                        disabled={loading}
                        aria-busy={loading}
                    >
                        <RefreshCw size={14} className={loading ? 'spin-icon' : ''} aria-hidden="true" />
                        <span>Refresh</span>
                    </button>
                </div>
            </div>

            {showOutOfPageRank && (
                <div className="out-of-page-rank-banner" role="status">
                    <span>
                        Your Rank: <strong>#{personalStats.rank}</strong>
                    </span>
                    <span>
                        {personalStats.total_points} pts · {personalStats.correct_predictions} correct ·{' '}
                        {Number(personalStats.accuracy).toFixed(1)}% acc
                    </span>
                </div>
            )}

            {loading && !leaderboard ? (
                <div aria-busy="true" aria-label="Loading live leaderboard">
                    <div className="skeleton skeleton-feed-row" />
                    <div className="skeleton skeleton-feed-row" />
                    <div className="skeleton skeleton-feed-row" />
                </div>
            ) : error && !leaderboard ? (
                <div className="panel-alert panel-alert--error" role="alert">
                    <div className="panel-alert-content">
                        <AlertTriangle size={16} aria-hidden="true" />
                        <span>{error}</span>
                    </div>
                    <button type="button" className="secondary-button compact-btn" onClick={onRefresh}>
                        <RefreshCw size={14} aria-hidden="true" />
                        <span>Retry</span>
                    </button>
                </div>
            ) : entries.length === 0 ? (
                <div className="empty-state-compact">
                    <Trophy size={24} className="state-icon-accent" aria-hidden="true" />
                    <p className="muted">
                        No scored predictions yet in Cycle #{displayedCycle}. Rankings update as soon as an over finishes.
                    </p>
                </div>
            ) : (
                <>
                    {error && (
                        <div className="panel-alert panel-alert--error" role="alert">
                            <div className="panel-alert-content">
                                <AlertTriangle size={15} aria-hidden="true" />
                                <span>{error}</span>
                            </div>
                        </div>
                    )}

                    <ul className="leaderboard-list">
                        {entries.map(entry => {
                            const medal = getMedalVariant(entry.rank)
                            const isSelf = entry.user_id === currentUserId
                            return (
                                <li
                                    key={entry.user_id}
                                    className={`leaderboard-row lb-medal-${medal} ${isSelf ? 'leaderboard-row--self' : ''}`}
                                >
                                    <div className="lb-rank-col">
                                        <span className={`lb-rank-badge lb-rank--${medal}`}>
                                            {entry.rank <= 3 ? (
                                                <Medal size={14} aria-hidden="true" />
                                            ) : null}
                                            <span>#{entry.rank}</span>
                                        </span>
                                    </div>

                                    <div className="lb-player-col">
                                        <div className="lb-name-row">
                                            <span className="lb-display-name">{entry.display_name}</span>
                                            {isSelf && <span className="self-tag">You</span>}
                                        </div>
                                        <span className="lb-sub-meta">
                                            {entry.correct_predictions}/{entry.total_scored} exact ·{' '}
                                            {Number(entry.accuracy).toFixed(1)}% acc
                                        </span>
                                    </div>

                                    <div className="lb-points-col">
                                        <strong className="lb-points-value">{entry.total_points}</strong>
                                        <span className="lb-points-label">pts</span>
                                    </div>
                                </li>
                            )
                        })}
                    </ul>
                </>
            )}

            <div className="leaderboard-footer">
                <div className="lb-updated-meta">
                    <Users size={13} aria-hidden="true" />
                    <span>
                        Updated{' '}
                        {leaderboard?.updated_at ? formatClockTime(leaderboard.updated_at) : '--:--:--'}
                    </span>
                </div>

                {pagination.total_pages > 1 && (
                    <div className="pagination-controls" aria-label="Leaderboard pagination">
                        <button
                            type="button"
                            className="secondary-button compact-btn"
                            onClick={() => onPageChange(pagination.page - 1)}
                            disabled={!pagination.has_prev || loading}
                            aria-label="Previous leaderboard page"
                        >
                            <ChevronLeft size={14} aria-hidden="true" />
                            <span>Prev</span>
                        </button>
                        <span className="pagination-status">
                            Page {pagination.page} of {pagination.total_pages}
                        </span>
                        <button
                            type="button"
                            className="secondary-button compact-btn"
                            onClick={() => onPageChange(pagination.page + 1)}
                            disabled={!pagination.has_next || loading}
                            aria-label="Next leaderboard page"
                        >
                            <span>Next</span>
                            <ChevronRight size={14} aria-hidden="true" />
                        </button>
                    </div>
                )}
            </div>
        </section>
    )
}

export default memo(LiveLeaderboard)
