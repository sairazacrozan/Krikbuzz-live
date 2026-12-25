import { memo } from 'react'
import DeliveryBadge from './DeliveryBadge'

const RECENT_LIMIT = 18

function RecentDeliveries({ balls, match, loading }) {
    if (loading && !match) {
        return (
            <section className="card recent-card" aria-busy="true" aria-label="Loading recent deliveries">
                <div className="skeleton skeleton-bar-sm" />
                <div className="skeleton skeleton-strip" />
            </section>
        )
    }

    if (!match) {
        return null
    }

    const currentInningsBalls = balls
        .filter(
            ball =>
                ball.match_cycle_id === match.match_cycle_id &&
                ball.innings === match.current_innings
        )
        .slice(-RECENT_LIMIT)

    return (
        <section className="card recent-card" aria-label="Recent deliveries in current innings">
            <div className="section-header-row">
                <h2 className="section-title">Recent Deliveries</h2>
                <span className="section-caption">
                    Cycle #{match.match_cycle_id} · Innings {match.current_innings}
                </span>
            </div>

            {currentInningsBalls.length === 0 ? (
                <p className="muted empty-inline-text">
                    No deliveries bowled yet in this innings.
                </p>
            ) : (
                <div className="recent-strip" role="list">
                    {currentInningsBalls.map((ball, index) => (
                        <div
                            key={`${ball.match_id}:${ball.seq}`}
                            className={`recent-ball-item ${
                                index === currentInningsBalls.length - 1
                                    ? 'recent-ball-item--latest'
                                    : ''
                            }`}
                            role="listitem"
                        >
                            <DeliveryBadge ball={ball} size="md" />
                            <span className="recent-notation">{ball.delivery_notation}</span>
                        </div>
                    ))}
                </div>
            )}
        </section>
    )
}

export default memo(RecentDeliveries)
