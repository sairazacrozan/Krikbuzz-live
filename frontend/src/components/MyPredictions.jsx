import { memo, useMemo, useState } from 'react'
import { History, Info, RefreshCw, ShieldAlert } from 'lucide-react'

import { getPredictionStatusMeta, toDisplayOverNumber } from '../utils/cricket'

const STATUS_FILTERS = [
    { value: 'all', label: 'All Statuses' },
    { value: 'pending', label: 'Pending' },
    { value: 'correct', label: 'Correct' },
    { value: 'adjacent', label: 'Adjacent' },
    { value: 'incorrect', label: 'Incorrect' },
    { value: 'void', label: 'Void' }
]

const INNINGS_FILTERS = [
    { value: 'all', label: 'All Innings' },
    { value: '1', label: '1st Innings' },
    { value: '2', label: '2nd Innings' }
]

function MyPredictions({
    predictions,
    predictionsCycleId,
    currentMatchCycleId,
    selectedCycleId,
    loading,
    error,
    authExpired,
    onSelectCycle,
    onRetry,
    onSignOut
}) {
    const [statusFilter, setStatusFilter] = useState('all')
    const [inningsFilter, setInningsFilter] = useState('all')

    const maxCycle = Math.max(1, currentMatchCycleId || 1, predictionsCycleId || 1)
    const activeCycle = selectedCycleId ?? predictionsCycleId ?? currentMatchCycleId ?? 1

    const cycleOptions = useMemo(() => {
        const list = []
        for (let c = maxCycle; c >= 1; c -= 1) {
            list.push(c)
        }
        return list
    }, [maxCycle])

    const filteredPredictions = useMemo(() => {
        return (Array.isArray(predictions) ? predictions : []).filter(item => {
            if (inningsFilter !== 'all' && String(item.innings) !== inningsFilter) {
                return false
            }
            if (statusFilter !== 'all') {
                const meta = getPredictionStatusMeta(item)
                if (meta.key !== statusFilter) {
                    return false
                }
            }
            return true
        })
    }, [predictions, statusFilter, inningsFilter])

    const hasVoid = (Array.isArray(predictions) ? predictions : []).some(
        item => item.status === 'void'
    )

    return (
        <section className="card history-panel" aria-label="My prediction history">
            <div className="section-header-row">
                <div>
                    <h2 className="section-title">My Predictions</h2>
                    <p className="section-caption">
                        Cycle #{activeCycle}
                        {activeCycle === currentMatchCycleId ? ' (Active)' : ' (Historical)'}
                    </p>
                </div>

                <div className="filter-bar">
                    <label htmlFor="my-pred-cycle" className="sr-only">
                        Filter by match cycle
                    </label>
                    <select
                        id="my-pred-cycle"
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

                    <label htmlFor="my-pred-innings" className="sr-only">
                        Filter by innings
                    </label>
                    <select
                        id="my-pred-innings"
                        className="compact-select"
                        value={inningsFilter}
                        onChange={e => setInningsFilter(e.target.value)}
                    >
                        {INNINGS_FILTERS.map(opt => (
                            <option key={opt.value} value={opt.value}>
                                {opt.label}
                            </option>
                        ))}
                    </select>

                    <label htmlFor="my-pred-status" className="sr-only">
                        Filter by prediction status
                    </label>
                    <select
                        id="my-pred-status"
                        className="compact-select"
                        value={statusFilter}
                        onChange={e => setStatusFilter(e.target.value)}
                    >
                        {STATUS_FILTERS.map(opt => (
                            <option key={opt.value} value={opt.value}>
                                {opt.label}
                            </option>
                        ))}
                    </select>
                </div>
            </div>

            {loading && predictions.length === 0 ? (
                <div aria-busy="true" aria-label="Loading prediction history">
                    <div className="skeleton skeleton-feed-row" />
                    <div className="skeleton skeleton-feed-row" />
                </div>
            ) : error && predictions.length === 0 ? (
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
            ) : filteredPredictions.length === 0 ? (
                <div className="empty-state-compact">
                    <History size={22} className="state-icon-accent" aria-hidden="true" />
                    <p className="muted">
                        {predictions.length === 0
                            ? `No predictions recorded yet for Cycle #${activeCycle}.`
                            : 'No predictions match your current filters.'}
                    </p>
                </div>
            ) : (
                <div className="prediction-history-table-wrap">
                    <ul className="prediction-history-list">
                        {filteredPredictions.map(item => {
                            const meta = getPredictionStatusMeta(item)
                            return (
                                <li key={item.id} className="prediction-history-row">
                                    <div className="prediction-history-main">
                                        <div className="prediction-history-title">
                                            <span>
                                                Cycle #{item.match_cycle_id} · Inn {item.innings} · Over{' '}
                                                {toDisplayOverNumber(item.over_number)}
                                            </span>
                                            <span className="bucket-chip">{item.bucket}</span>
                                        </div>
                                        <div className="prediction-history-meta">
                                            <span>
                                                Actual:{' '}
                                                {item.actual_runs != null
                                                    ? `${item.actual_runs} runs`
                                                    : 'Awaiting over end'}
                                            </span>
                                        </div>
                                    </div>

                                    <div className="prediction-history-outcome">
                                        <span className={`pred-status-badge pred-status--${meta.variant}`}>
                                            {meta.label}
                                        </span>
                                        <span className="pred-points">
                                            {item.points_awarded != null
                                                ? `+${item.points_awarded} pts`
                                                : '—'}
                                        </span>
                                    </div>
                                </li>
                            )
                        })}
                    </ul>
                </div>
            )}

            <p className="void-explanation">
                <Info size={13} aria-hidden="true" />
                <span>
                    {hasVoid
                        ? 'Void (0 pts): Partially completed final overs and unplayed future overs are voided automatically when an innings ends early (all-out or chase completed).'
                        : 'Note: Predictions for incomplete or unplayed overs when an innings ends early are marked Void (0 pts) without affecting accuracy.'}
                </span>
            </p>
        </section>
    )
}

export default memo(MyPredictions)
