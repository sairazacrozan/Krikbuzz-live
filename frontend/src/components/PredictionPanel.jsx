import { memo, useState } from 'react'
import {
    AlertCircle,
    CheckCircle2,
    Clock,
    RefreshCw,
    ShieldAlert,
    Target
} from 'lucide-react'

import { toDisplayOverNumber } from '../utils/cricket'

const BUCKET_OPTIONS = [
    { value: '0-5', label: '0–5', hint: 'Tight over' },
    { value: '6-10', label: '6–10', hint: 'Steady scoring' },
    { value: '11+', label: '11+', hint: 'Big over' }
]

function resolveEmptyNotice(match, eligibility) {
    if (match?.status === 'completed' || eligibility?.match_status === 'completed') {
        return 'This match cycle is completed. A new cycle will open automatically on the next delivery.'
    }

    if (
        match?.current_innings === 1 &&
        (match?.wickets >= 10 || match?.legal_balls >= 120)
    ) {
        return 'Innings break in progress. Second innings overs will open once play resumes.'
    }

    if (eligibility?.reason) {
        return eligibility.reason
    }

    return 'No open overs are currently available to predict in this innings.'
}

function PredictionPanel({
    match,
    eligibility,
    loading,
    error,
    submitting,
    submitError,
    submitSuccess,
    authExpired,
    onSubmit,
    onRetryEligibility,
    onSignOut,
    onClearNotice
}) {
    const [chosenOver, setChosenOver] = useState(null)
    const [selectedBucket, setSelectedBucket] = useState('6-10')

    const availableOvers = Array.isArray(eligibility?.available_overs)
        ? eligibility.available_overs
        : []
    const nextOver = eligibility?.next_available_over ?? null
    const effectiveOver =
        chosenOver !== null && availableOvers.includes(chosenOver)
            ? chosenOver
            : nextOver

    const activeCycle = eligibility?.match_cycle_id ?? match?.match_cycle_id ?? 1
    const activeInnings = eligibility?.current_innings ?? match?.current_innings ?? 1
    const canPredict = Boolean(eligibility?.can_predict && effectiveOver !== null && !authExpired)

    async function handleFormSubmit(event) {
        event.preventDefault()
        if (!canPredict || submitting || effectiveOver === null) {
            return
        }
        await onSubmit({
            innings: activeInnings,
            over: effectiveOver,
            bucket: selectedBucket
        })
    }

    return (
        <section
            id="predictions-section"
            className="card prediction-panel"
            aria-label="Over prediction panel"
        >
            <div className="section-header-row">
                <div>
                    <h2 className="section-title">Over Runs Prediction</h2>
                    <p className="section-caption">
                        Cycle #{activeCycle} · Innings {activeInnings} · Next open:{' '}
                        {nextOver !== null ? `Over ${toDisplayOverNumber(nextOver)}` : 'None'}
                    </p>
                </div>

                <span className="rules-pill" title="Scoring rules per completed over">
                    <Target size={14} aria-hidden="true" />
                    <span>Exact 10 · Adjacent 3 · Miss 0</span>
                </span>
            </div>

            {loading && !eligibility ? (
                <div aria-busy="true" aria-label="Loading prediction availability">
                    <div className="skeleton skeleton-bar-sm" />
                    <div className="skeleton skeleton-strip" />
                </div>
            ) : error && !eligibility ? (
                <div className="panel-alert panel-alert--error" role="alert">
                    <div className="panel-alert-content">
                        <AlertCircle size={16} aria-hidden="true" />
                        <span>{error}</span>
                    </div>
                    <button
                        type="button"
                        className="secondary-button compact-btn"
                        onClick={onRetryEligibility}
                    >
                        <RefreshCw size={14} aria-hidden="true" />
                        <span>Retry</span>
                    </button>
                </div>
            ) : (
                <form className="prediction-form" onSubmit={handleFormSubmit} noValidate>
                    {canPredict ? (
                        <>
                            <div className="prediction-over-row">
                                <label htmlFor="prediction-over-select" className="prediction-label">
                                    Target Over (Innings {activeInnings})
                                </label>
                                <select
                                    id="prediction-over-select"
                                    className="prediction-select"
                                    value={String(effectiveOver)}
                                    onChange={e => {
                                        onClearNotice?.()
                                        setChosenOver(Number(e.target.value))
                                    }}
                                    disabled={submitting}
                                >
                                    {availableOvers.map(zeroOver => (
                                        <option key={zeroOver} value={String(zeroOver)}>
                                            Over {toDisplayOverNumber(zeroOver)}
                                            {zeroOver === nextOver ? ' (Next Open)' : ''}
                                        </option>
                                    ))}
                                </select>
                            </div>

                            <div className="bucket-group-wrapper">
                                <span id="bucket-group-label" className="prediction-label">
                                    Predict Total Runs in Over {toDisplayOverNumber(effectiveOver)}
                                </span>
                                <div
                                    className="bucket-grid"
                                    role="radiogroup"
                                    aria-labelledby="bucket-group-label"
                                >
                                    {BUCKET_OPTIONS.map(option => {
                                        const isSelected = selectedBucket === option.value
                                        return (
                                            <button
                                                key={option.value}
                                                type="button"
                                                role="radio"
                                                aria-checked={isSelected}
                                                className={`bucket-option ${isSelected ? 'bucket-option--selected' : ''}`}
                                                onClick={() => {
                                                    onClearNotice?.()
                                                    setSelectedBucket(option.value)
                                                }}
                                                disabled={submitting}
                                            >
                                                <span className="bucket-value">{option.label}</span>
                                                <span className="bucket-hint">{option.hint}</span>
                                            </button>
                                        )
                                    })}
                                </div>
                            </div>

                            <button
                                type="submit"
                                className="primary-button prediction-submit-btn"
                                disabled={submitting || !canPredict}
                                aria-busy={submitting}
                            >
                                {submitting
                                    ? 'Submitting Prediction...'
                                    : `Lock ${selectedBucket} for Over ${toDisplayOverNumber(effectiveOver)}`}
                            </button>
                        </>
                    ) : (
                        <div className="panel-alert panel-alert--info" role="status">
                            <div className="panel-alert-content">
                                <Clock size={16} aria-hidden="true" />
                                <span>{resolveEmptyNotice(match, eligibility)}</span>
                            </div>
                        </div>
                    )}

                    {submitSuccess && (
                        <div className="panel-alert panel-alert--success" role="status" aria-live="polite">
                            <div className="panel-alert-content">
                                <CheckCircle2 size={16} aria-hidden="true" />
                                <span>{submitSuccess}</span>
                            </div>
                        </div>
                    )}

                    {(submitError || error) && (
                        <div className="panel-alert panel-alert--error" role="alert">
                            <div className="panel-alert-content">
                                <ShieldAlert size={16} aria-hidden="true" />
                                <span>{submitError || error}</span>
                            </div>
                            {authExpired ? (
                                <button
                                    type="button"
                                    className="secondary-button compact-btn"
                                    onClick={onSignOut}
                                >
                                    Sign in again
                                </button>
                            ) : (
                                <button
                                    type="button"
                                    className="secondary-button compact-btn"
                                    onClick={onRetryEligibility}
                                >
                                    Refresh
                                </button>
                            )}
                        </div>
                    )}

                    <p className="prediction-footnote">
                        Overs close immediately on the first bowled delivery (including wides and no-balls). Extras count toward over totals.
                    </p>
                </form>
            )}
        </section>
    )
}

export default memo(PredictionPanel)
