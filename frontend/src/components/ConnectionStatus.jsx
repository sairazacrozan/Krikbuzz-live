import { RefreshCw, Wifi, WifiOff } from 'lucide-react'

const STATE_CONFIG = {
    live: {
        label: 'Live WebSocket',
        tone: 'live'
    },
    connecting: {
        label: 'Connecting',
        tone: 'connecting'
    },
    reconnecting: {
        label: 'Reconnecting',
        tone: 'reconnecting'
    },
    offline: {
        label: 'Offline',
        tone: 'offline'
    }
}

export default function ConnectionStatus({
    connectionState,
    isStale,
    onRetry
}) {
    const config = STATE_CONFIG[connectionState] || STATE_CONFIG.connecting
    const showRetry = connectionState !== 'live' || isStale

    return (
        <div className="connection-status-group" role="status" aria-live="polite">
            <span className={`connection-pill connection-pill--${config.tone}`}>
                {connectionState === 'offline' ? (
                    <WifiOff size={14} aria-hidden="true" />
                ) : (
                    <Wifi size={14} aria-hidden="true" />
                )}
                <span>{config.label}</span>
            </span>

            {isStale && (
                <span className="stale-badge" title="No recent live ball progression">
                    Stale match data
                </span>
            )}

            {showRetry && onRetry && (
                <button
                    type="button"
                    className="retry-chip"
                    onClick={onRetry}
                    aria-label="Retry live WebSocket connection"
                >
                    <RefreshCw size={13} aria-hidden="true" />
                    <span>Retry</span>
                </button>
            )}
        </div>
    )
}
