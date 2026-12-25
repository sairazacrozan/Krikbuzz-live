import { memo, useState } from 'react'
import {
    AlertTriangle,
    HelpCircle,
    RefreshCw,
    Send,
    ShieldAlert,
    Sparkles
} from 'lucide-react'

import { formatClockTime } from '../utils/cricket'

const QUICK_QUESTIONS = [
    'Who is ahead right now and what is the run rate?',
    'Who are the top batters and wicket-takers so far?',
    'How did the most recent deliveries go?'
]

const MAX_QUESTION_LENGTH = 300

function AskTheMatch({
    qaHistory,
    asking,
    askError,
    authExpired,
    summary,
    summaryLoading,
    summaryError,
    onAskQuestion,
    onRefreshSummary,
    onClearError,
    onSignOut
}) {
    const [question, setQuestion] = useState('')
    const trimmedLen = question.trim().length
    const canAsk = !asking && !authExpired && trimmedLen >= 3 && trimmedLen <= MAX_QUESTION_LENGTH

    async function handleSubmit(event) {
        event.preventDefault()
        if (!canAsk) {
            return
        }
        const ok = await onAskQuestion(question)
        if (ok) {
            setQuestion('')
        }
    }

    async function handleQuickAsk(preset) {
        if (asking || authExpired) {
            return
        }
        onClearError?.()
        await onAskQuestion(preset)
    }

    return (
        <section
            id="ask-match-section"
            className="card ask-panel"
            aria-label="Ask the Match AI insights"
        >
            <div className="section-header-row">
                <div>
                    <h2 className="section-title">Ask the Match</h2>
                    <p className="section-caption">
                        Grounded exclusively in persisted live match stats
                    </p>
                </div>

                <span className="ai-mod-pill">
                    <Sparkles size={13} aria-hidden="true" />
                    <span>Grounded Gemini AI</span>
                </span>
            </div>

            <div className="summary-box">
                <div className="summary-box-header">
                    <div className="summary-heading-stack">
                        <span className="summary-badge">
                            {summary?.source === 'ai' ? 'AI Match Recap' : 'Live Match Recap'}
                            {summary ? ` · Cycle #${summary.match_cycle_id} Inn ${summary.innings}` : ''}
                        </span>
                        <h3 className="summary-title">Editorial Match &amp; Innings Report</h3>
                    </div>
                    <button
                        type="button"
                        className="secondary-button compact-btn"
                        onClick={onRefreshSummary}
                        disabled={summaryLoading}
                        aria-busy={summaryLoading}
                    >
                        <RefreshCw size={13} className={summaryLoading ? 'spin-icon' : ''} aria-hidden="true" />
                        <span>Summary</span>
                    </button>
                </div>

                {summary?.stats_snapshot && (
                    <div className="summary-highlights-strip" aria-label="Grounded snapshot figures">
                        {summary.stats_snapshot.score != null && (
                            <span className="summary-stat-pill">
                                Score: {summary.stats_snapshot.score}
                            </span>
                        )}
                        {summary.stats_snapshot.overs != null && (
                            <span className="summary-stat-pill">
                                Overs: {summary.stats_snapshot.overs}
                            </span>
                        )}
                        {summary.stats_snapshot.current_run_rate != null && (
                            <span className="summary-stat-pill">
                                CRR: {Number(summary.stats_snapshot.current_run_rate).toFixed(2)}
                            </span>
                        )}
                        {summary.stats_snapshot.target_score != null && (
                            <span className="summary-stat-pill">
                                Target: {summary.stats_snapshot.target_score}
                            </span>
                        )}
                    </div>
                )}

                {summaryLoading && !summary ? (
                    <div className="skeleton skeleton-bar-sm" />
                ) : summaryError && !summary ? (
                    <p className="muted">{summaryError}</p>
                ) : (
                    <p className="summary-text">
                        {summary?.summary || 'Live recap updates automatically as deliveries unfold.'}
                    </p>
                )}
            </div>

            <div className="quick-ask-row" aria-label="Suggested questions">
                {QUICK_QUESTIONS.map(preset => (
                    <button
                        key={preset}
                        type="button"
                        className="quick-ask-chip"
                        onClick={() => handleQuickAsk(preset)}
                        disabled={asking || authExpired}
                    >
                        {preset}
                    </button>
                ))}
            </div>

            <form className="ask-form" onSubmit={handleSubmit} noValidate>
                <div className="chat-input-group">
                    <label htmlFor="ask-match-input" className="sr-only">
                        Ask a question about this match
                    </label>
                    <input
                        id="ask-match-input"
                        type="text"
                        className="chat-input"
                        maxLength={MAX_QUESTION_LENGTH}
                        value={question}
                        placeholder="Ask about score, run rates, top batters, bowlers, or recent overs..."
                        onChange={e => {
                            onClearError?.()
                            setQuestion(e.target.value)
                        }}
                        disabled={asking || authExpired}
                    />
                    <button
                        type="submit"
                        className="primary-button chat-send-btn"
                        disabled={!canAsk}
                        aria-busy={asking}
                    >
                        <Send size={15} aria-hidden="true" />
                        <span>{asking ? 'Analyzing...' : 'Ask'}</span>
                    </button>
                </div>
            </form>

            {askError && (
                <div className="panel-alert panel-alert--error" role="alert">
                    <div className="panel-alert-content">
                        {authExpired ? (
                            <ShieldAlert size={16} aria-hidden="true" />
                        ) : (
                            <AlertTriangle size={16} aria-hidden="true" />
                        )}
                        <span>{askError}</span>
                    </div>
                    {authExpired && (
                        <button type="button" className="secondary-button compact-btn" onClick={onSignOut}>
                            Sign in again
                        </button>
                    )}
                </div>
            )}

            <div aria-live="polite">
                {qaHistory.length === 0 ? (
                    <div className="empty-state-compact">
                        <HelpCircle size={22} className="state-icon-accent" aria-hidden="true" />
                        <p className="muted">
                            Ask a question above to get a fact-checked answer from persisted match records.
                        </p>
                    </div>
                ) : (
                    <ul className="qa-list">
                        {qaHistory.map((item, idx) => {
                            const isVerifiedAi = item.verification_status !== 'deterministic_fallback'
                            return (
                                <li key={`${item.answered_at}-${idx}`} className="qa-item">
                                    <div className="qa-q-row">
                                        <span className="qa-q-text">{item.question}</span>
                                        <span className={`qa-source-badge ${isVerifiedAi ? 'qa-source--ai' : 'qa-source--det'}`}>
                                            {isVerifiedAi ? 'Verified AI' : 'Verified Stats Fallback'}
                                        </span>
                                    </div>
                                    <p className="qa-answer-text">{item.answer}</p>
                                    {Array.isArray(item.grounded_facts) && item.grounded_facts.length > 0 && (
                                        <div className="qa-facts-row">
                                            {item.grounded_facts.map((fact, fIdx) => (
                                                <span key={fIdx} className="qa-fact-chip">
                                                    {fact}
                                                </span>
                                            ))}
                                        </div>
                                    )}
                                    <div className="qa-meta-footer">
                                        <span>
                                            Cycle #{item.match_cycle_id} · Model: {item.model} · Fresh as of{' '}
                                            {formatClockTime(item.answered_at)}
                                        </span>
                                    </div>
                                </li>
                            )
                        })}
                    </ul>
                )}
            </div>
        </section>
    )
}

export default memo(AskTheMatch)
