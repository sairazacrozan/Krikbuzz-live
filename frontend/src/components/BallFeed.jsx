import { memo } from 'react'
import { Activity, Sparkles } from 'lucide-react'

import { formatBallDescription, formatClockTime } from '../utils/cricket'
import DeliveryBadge from './DeliveryBadge'

function groupBallsNewestFirst(balls) {
    const newestFirst = [...balls].sort((a, b) => b.seq - a.seq)
    const groups = []

    for (const ball of newestFirst) {
        const groupKey = `${ball.match_cycle_id}-${ball.innings}`
        const lastGroup = groups[groups.length - 1]

        if (lastGroup && lastGroup.key === groupKey) {
            lastGroup.items.push(ball)
        } else {
            groups.push({
                key: groupKey,
                cycleId: ball.match_cycle_id,
                innings: ball.innings,
                items: [ball]
            })
        }
    }

    return groups
}

function BallFeed({ balls, match, loading }) {
    if (loading && balls.length === 0) {
        return (
            <section className="card feed-card" aria-busy="true" aria-label="Loading ball-by-ball feed">
                <div className="skeleton skeleton-bar-sm" />
                <div className="skeleton skeleton-feed-row" />
                <div className="skeleton skeleton-feed-row" />
                <div className="skeleton skeleton-feed-row" />
            </section>
        )
    }

    if (!match && balls.length === 0) {
        return null
    }

    const groups = groupBallsNewestFirst(balls)

    return (
        <section className="card feed-card" aria-label="Ball-by-ball feed">
            <div className="section-header-row">
                <div>
                    <h2 className="section-title">Ball-by-Ball Feed</h2>
                    <p className="section-caption">
                        Structured live delivery events (newest first)
                    </p>
                </div>
                <span className="meta-pill">{balls.length} loaded</span>
            </div>

            {groups.length === 0 ? (
                <div className="empty-feed-box">
                    <Activity size={24} className="state-icon-accent" aria-hidden="true" />
                    <p className="muted">
                        Waiting for the next delivery from the match simulator.
                    </p>
                </div>
            ) : (
                <div className="feed-groups">
                    {groups.map(group => (
                        <div key={group.key} className="feed-group">
                            <div className="feed-group-header">
                                <span>
                                    Match Cycle {group.cycleId} · Innings {group.innings}
                                </span>
                                <span>{group.items.length} deliveries</span>
                            </div>

                            <ul className="feed-list">
                                {group.items.map(ball => (
                                    <li
                                        key={`${ball.match_id}:${ball.seq}`}
                                        className={`feed-item ${
                                            ball.is_wicket ? 'feed-item--wicket' : ''
                                        }`}
                                    >
                                        <div className="feed-item-left">
                                            <span className="feed-over-chip">
                                                {ball.delivery_notation}
                                            </span>
                                            <DeliveryBadge ball={ball} size="sm" />
                                        </div>

                                        <div className="feed-item-body">
                                            {(ball.bowler || ball.batter) && (
                                                <div className="feed-matchup">
                                                    {ball.bowler || 'Bowler'} to {ball.batter || 'Batter'}
                                                </div>
                                            )}

                                            <p className="feed-description">
                                                {formatBallDescription(ball)}
                                            </p>

                                            <div className="feed-meta-row">
                                                <span>
                                                    Score: <strong>{ball.score_runs}/{ball.score_wickets}</strong> ({ball.score_overs} ov)
                                                </span>

                                                {ball.commentarySource === 'ai' || ball.commentary_source === 'ai' ? (
                                                    <span className="feed-tag feed-tag--ai">
                                                        <Sparkles size={11} aria-hidden="true" />
                                                        <span>AI Commentary</span>
                                                    </span>
                                                ) : (
                                                    <span className="feed-tag feed-tag--factual">
                                                        Factual
                                                    </span>
                                                )}

                                                {ball.extra_type && (
                                                    <span className="feed-tag feed-tag--extra">
                                                        {ball.extra_type.replace('_', ' ')} +{ball.extra_runs}
                                                    </span>
                                                )}

                                                {!ball.is_legal_delivery && (
                                                    <span className="feed-tag">Illegal delivery</span>
                                                )}

                                                {ball.is_wicket && (
                                                    <span className="feed-tag feed-tag--wicket">
                                                        Wicket
                                                    </span>
                                                )}

                                                <span className="feed-time">
                                                    {formatClockTime(ball.created_at)}
                                                </span>
                                            </div>
                                        </div>
                                    </li>
                                ))}
                            </ul>
                        </div>
                    ))}
                </div>
            )}
        </section>
    )
}

export default memo(BallFeed)
