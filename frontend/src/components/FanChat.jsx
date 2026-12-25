import { memo, useEffect, useRef, useState } from 'react'
import {
    AlertTriangle,
    ArrowDown,
    Clock,
    MessageSquare,
    RefreshCw,
    Send,
    ShieldAlert,
    ShieldCheck
} from 'lucide-react'

import { formatClockTime, getInitials } from '../utils/cricket'

const MAX_MESSAGE_LENGTH = 500

const CONNECTION_LABELS = {
    live: 'Live',
    reconnecting: 'Reconnecting',
    connecting: 'Connecting',
    offline: 'Offline'
}

function FanChat({
    messages,
    currentUserId,
    connectionState,
    loadingHistory,
    loadingOlder,
    hasMoreOlder,
    historyError,
    sending,
    sendError,
    moderationReason,
    aiUnavailable,
    rateLimitSeconds,
    authExpired,
    lastAnnouncement,
    onSendMessage,
    onLoadOlder,
    onRetryHistory,
    onClearError,
    onSignOut
}) {
    const [draft, setDraft] = useState('')
    const [showJumpButton, setShowJumpButton] = useState(false)
    const listRef = useRef(null)
    const isNearBottomRef = useRef(true)

    const trimmedLength = draft.trim().length
    const isRateLimited = rateLimitSeconds > 0
    const canSubmit =
        !sending &&
        !isRateLimited &&
        !authExpired &&
        trimmedLength > 0 &&
        trimmedLength <= MAX_MESSAGE_LENGTH

    useEffect(() => {
        const container = listRef.current
        if (!container) {
            return
        }
        if (isNearBottomRef.current) {
            container.scrollTop = container.scrollHeight
        }
    }, [messages.length])

    function handleScroll() {
        const container = listRef.current
        if (!container) {
            return
        }
        const distanceFromBottom =
            container.scrollHeight - container.scrollTop - container.clientHeight
        const nearBottom = distanceFromBottom < 80
        isNearBottomRef.current = nearBottom
        setShowJumpButton(!nearBottom && messages.length > 0)
    }

    function jumpToBottom() {
        const container = listRef.current
        if (!container) {
            return
        }
        container.scrollTop = container.scrollHeight
        isNearBottomRef.current = true
        setShowJumpButton(false)
    }

    async function handleSubmit(event) {
        event.preventDefault()
        if (!canSubmit) {
            return
        }
        const ok = await onSendMessage(draft)
        if (ok) {
            setDraft('')
            isNearBottomRef.current = true
            setShowJumpButton(false)
        }
    }

    const connLabel = CONNECTION_LABELS[connectionState] || 'Connecting'

    return (
        <section
            id="fanchat-section"
            className="card chat-panel"
            aria-label="Live fan chat"
        >
            <div className="section-header-row">
                <div>
                    <h2 className="section-title">Fan Chat</h2>
                    <p className="section-caption">
                        Live match discussion · Plain text only
                    </p>
                </div>

                <div className="chat-header-badges">
                    <span
                        className={`ai-mod-pill ${aiUnavailable ? 'ai-mod-pill--offline' : ''}`}
                        title={
                            aiUnavailable
                                ? 'AI moderation provider is temporarily unavailable; new posts paused safely'
                                : 'Messages are screened by AI moderation before posting'
                        }
                    >
                        {aiUnavailable ? (
                            <ShieldAlert size={13} aria-hidden="true" />
                        ) : (
                            <ShieldCheck size={13} aria-hidden="true" />
                        )}
                        <span>{aiUnavailable ? 'Moderation Offline' : 'AI Moderated'}</span>
                    </span>
                    <span className={`chat-conn-pill chat-conn--${connectionState}`}>
                        {connLabel}
                    </span>
                </div>
            </div>

            {lastAnnouncement && (
                <p className="sr-only" aria-live="polite">
                    {lastAnnouncement}
                </p>
            )}

            <div className="chat-feed-wrapper">
                {hasMoreOlder && (
                    <div className="chat-older-bar">
                        <button
                            type="button"
                            className="secondary-button compact-btn"
                            onClick={onLoadOlder}
                            disabled={loadingOlder}
                            aria-busy={loadingOlder}
                        >
                            {loadingOlder ? 'Loading older...' : 'Load older messages'}
                        </button>
                    </div>
                )}

                {loadingHistory && messages.length === 0 ? (
                    <div className="chat-skeletons" aria-busy="true" aria-label="Loading chat history">
                        <div className="skeleton skeleton-feed-row" />
                        <div className="skeleton skeleton-feed-row" />
                    </div>
                ) : historyError && messages.length === 0 ? (
                    <div className="panel-alert panel-alert--error" role="alert">
                        <div className="panel-alert-content">
                            <AlertTriangle size={16} aria-hidden="true" />
                            <span>{historyError}</span>
                        </div>
                        <button type="button" className="secondary-button compact-btn" onClick={onRetryHistory}>
                            <RefreshCw size={14} aria-hidden="true" />
                            <span>Retry</span>
                        </button>
                    </div>
                ) : messages.length === 0 ? (
                    <div className="empty-state-compact">
                        <MessageSquare size={24} className="state-icon-accent" aria-hidden="true" />
                        <p className="muted">
                            No chat messages yet. Cheer cleanly for your side!
                        </p>
                    </div>
                ) : (
                    <div
                        ref={listRef}
                        className="chat-message-list"
                        onScroll={handleScroll}
                        role="log"
                        aria-label="Chat messages"
                    >
                        {messages.map(msg => {
                            const isSelf = msg.user_id === currentUserId
                            return (
                                <article
                                    key={msg.id}
                                    className={`chat-message-row ${isSelf ? 'chat-message-row--self' : ''}`}
                                >
                                    <div className="chat-avatar" aria-hidden="true">
                                        {getInitials(msg.display_name)}
                                    </div>
                                    <div className="chat-bubble-body">
                                        <div className="chat-meta-row">
                                            <span className="chat-sender-name">
                                                {msg.display_name}
                                            </span>
                                            {isSelf && <span className="self-tag">You</span>}
                                            <span className="chat-timestamp">
                                                {formatClockTime(msg.created_at)}
                                            </span>
                                        </div>
                                        <p className="chat-message-text">{msg.text}</p>
                                    </div>
                                </article>
                            )
                        })}
                    </div>
                )}

                {showJumpButton && (
                    <button
                        type="button"
                        className="secondary-button compact-btn chat-jump-btn"
                        onClick={jumpToBottom}
                    >
                        <ArrowDown size={13} aria-hidden="true" />
                        <span>Latest messages</span>
                    </button>
                )}
            </div>

            {sendError && (
                <div
                    className={`panel-alert ${moderationReason ? 'panel-alert--warn' : 'panel-alert--error'}`}
                    role="alert"
                    data-ai-unavailable={aiUnavailable ? 'true' : undefined}
                >
                    <div className="panel-alert-content">
                        {isRateLimited ? (
                            <Clock size={16} aria-hidden="true" />
                        ) : (
                            <ShieldAlert size={16} aria-hidden="true" />
                        )}
                        <span>
                            {isRateLimited
                                ? `Slow down — you can send again in ${rateLimitSeconds}s.`
                                : sendError}
                        </span>
                    </div>
                    {authExpired && (
                        <button type="button" className="secondary-button compact-btn" onClick={onSignOut}>
                            Sign in again
                        </button>
                    )}
                </div>
            )}

            <form className="chat-composer" onSubmit={handleSubmit} noValidate>
                <div className="chat-input-group">
                    <label htmlFor="fan-chat-input" className="sr-only">
                        Send a fan chat message
                    </label>
                    <input
                        id="fan-chat-input"
                        type="text"
                        className="chat-input"
                        value={draft}
                        maxLength={MAX_MESSAGE_LENGTH}
                        placeholder={
                            isRateLimited
                                ? `Cooldown: ${rateLimitSeconds}s...`
                                : 'Share your reaction to the match...'
                        }
                        onChange={e => {
                            onClearError?.()
                            setDraft(e.target.value)
                        }}
                        disabled={sending || authExpired}
                        aria-describedby="chat-char-count"
                    />
                    <button
                        type="submit"
                        className="primary-button chat-send-btn"
                        disabled={!canSubmit}
                        aria-busy={sending}
                        aria-label={isRateLimited ? `Wait ${rateLimitSeconds} seconds` : 'Send chat message'}
                    >
                        <Send size={15} aria-hidden="true" />
                        <span>
                            {sending
                                ? 'Checking...'
                                : isRateLimited
                                  ? `${rateLimitSeconds}s`
                                  : 'Send'}
                        </span>
                    </button>
                </div>

                <div className="chat-composer-footer">
                    <span className="chat-policy-hint">
                        Max 5 messages / 10s · Cricket banter welcome, abuse blocked
                    </span>
                    <span
                        id="chat-char-count"
                        className={`chat-char-count ${trimmedLength > MAX_MESSAGE_LENGTH ? 'chat-char-count--over' : ''}`}
                    >
                        {draft.length} / {MAX_MESSAGE_LENGTH}
                    </span>
                </div>
            </form>
        </section>
    )
}

export default memo(FanChat)
