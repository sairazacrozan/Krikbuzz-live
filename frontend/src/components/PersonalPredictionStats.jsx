import { memo } from 'react'
import { Award, RefreshCw, ShieldAlert } from 'lucide-react'

function PersonalPredictionStats({
    stats,
    loading,
    error,
    authExpired,
    lastAnnouncement,
    onRetry,
    onSignOut
}) {
    const hasRank = stats?.rank != null

    return (
        <section className="card stats-panel" aria-label="Your prediction statistics">
            <div className="section-header-row">
                <div>
                    <h2 className="section-title">Your Match Stats</h2>
                    <p className="section-caption">
                        {stats ? `Cycle #${stats.match_cycle_id}` : 'Personal prediction performance'}
                    </p>
                </div>

                {stats && (
                    <span className="rank-chip">
                        <Award size={14} aria-hidden="true" />
                        <span>{hasRank ? `Rank #${stats.rank}` : 'Unranked'}</span>
                    </span>
                )}
            </div>

            {lastAnnouncement && (
                <p className="sr-only" aria-live="polite">
                    {lastAnnouncement}
                </p>
            )}

            {loading && !stats ? (
                <div className="stats-grid" aria-busy="true" aria-label="Loading personal statistics">
                    <div className="skeleton skeleton-stat-box" />
                    <div className="skeleton skeleton-stat-box" />
                    <div className="skeleton skeleton-stat-box" />
                    <div className="skeleton skeleton-stat-box" />
                    <div className="skeleton skeleton-stat-box" />
                    <div className="skeleton skeleton-stat-box" />
                </div>
            ) : error && !stats ? (
                <div className="panel-alert panel-alert--error" role="alert">
                    <div className="panel-alert-content">
                        <ShieldAlert size={16} aria-hidden="true" />
                        <span>{error}</span>
                    </div>
                    {authExpired ? (
                        <button type="button" className="secondary-button compact-btn" onClick={onSignOut}>
                            Sign in again
                        </button>
                    ) : (
                        <button type="button" className="secondary-button compact-btn" onClick={onRetry}>
                            <RefreshCw size={14} aria-hidden="true" />
                            <span>Retry</span>
                        </button>
                    )}
                </div>
            ) : (
                <>
                    <div className="stats-grid">
                        <div className="stat-tile stat-tile--highlight">
                            <span className="stat-label">Total Points</span>
                            <strong className="stat-value stat-value--accent">
                                {stats?.total_points ?? 0}
                            </strong>
                        </div>
                        <div className="stat-tile stat-tile--highlight">
                            <span className="stat-label">Current Rank</span>
                            <strong className="stat-value">
                                {hasRank ? `#${stats.rank}` : 'Unranked'}
                            </strong>
                        </div>
                        <div className="stat-tile">
                            <span className="stat-label">Accuracy</span>
                            <strong className="stat-value">
                                {Number(stats?.accuracy ?? 0).toFixed(1)}%
                            </strong>
                            <div
                                className="accuracy-progress-track"
                                role="progressbar"
                                aria-label="Prediction accuracy"
                                aria-valuenow={Math.min(100, Math.max(0, Math.round(Number(stats?.accuracy ?? 0))))}
                                aria-valuemin={0}
                                aria-valuemax={100}
                            >
                                <div
                                    className="accuracy-progress-fill"
                                    style={{
                                        width: `${Math.min(100, Math.max(0, Number(stats?.accuracy ?? 0)))}%`,
                                    }}
                                />
                            </div>
                        </div>
                        <div className="stat-tile">
                            <span className="stat-label">Correct</span>
                            <strong className="stat-value">
                                {stats?.correct_predictions ?? 0}
                            </strong>
                        </div>
                        <div className="stat-tile">
                            <span className="stat-label">Pending</span>
                            <strong className="stat-value">
                                {stats?.pending_predictions ?? 0}
                            </strong>
                        </div>
                        <div className="stat-tile">
                            <span className="stat-label">Total Scored</span>
                            <strong className="stat-value">
                                {stats?.total_scored ?? 0}
                            </strong>
                        </div>
                    </div>

                    <p className="stats-breakdown-note">
                        {hasRank
                            ? `Adjacent: ${stats?.adjacent_predictions ?? 0} · Incorrect: ${stats?.incorrect_predictions ?? 0} · Void: ${stats?.void_predictions ?? 0}`
                            : 'Complete one predicted over to enter competitive rankings.'}
                    </p>
                </>
            )}
        </section>
    )
}

export default memo(PersonalPredictionStats)
