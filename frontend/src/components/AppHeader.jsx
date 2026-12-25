import { LogOut, ShieldCheck, Trophy, User } from 'lucide-react'

import ConnectionStatus from './ConnectionStatus'

const UPCOMING_MODULES = []

export default function AppHeader({
    user,
    onLogout,
    connectionState,
    isStale,
    onRetry
}) {
    const isAdmin = user?.role === 'admin'

    return (
        <header className="app-header">
            <div className="app-header-inner">
                <div className="header-top-row">
                    <div className="brand-lockup">
                        <div className="brand-icon-box" aria-hidden="true">
                            <Trophy size={20} />
                        </div>
                        <div>
                            <h1 className="brand-title">Krikbuzz Live</h1>
                            <p className="brand-subtitle">Match Centre</p>
                        </div>
                    </div>

                    <div className="header-actions">
                        <ConnectionStatus
                            connectionState={connectionState}
                            isStale={isStale}
                            onRetry={onRetry}
                        />

                        <div className="user-pill" aria-label={`Signed in as ${user?.name || 'User'}`}>
                            {isAdmin ? (
                                <ShieldCheck size={15} className="role-icon-admin" aria-hidden="true" />
                            ) : (
                                <User size={15} className="role-icon-fan" aria-hidden="true" />
                            )}
                            <span className="user-pill-name">{user?.name}</span>
                            <span className={`role-tag ${isAdmin ? 'role-tag--admin' : ''}`}>
                                {isAdmin ? 'Administrator' : 'Cricket Fan'}
                            </span>
                        </div>

                        <button
                            type="button"
                            className="logout-button"
                            onClick={onLogout}
                        >
                            <LogOut size={16} aria-hidden="true" />
                            <span>Logout</span>
                        </button>
                    </div>
                </div>

                <nav className="module-nav" aria-label="Match Centre sections">
                    <a href="#scoreboard-section" className="nav-item nav-item--active" aria-current="page">
                        Live Match Centre
                    </a>

                    <a href="#predictions-section" className="nav-item nav-item--link">
                        Predictions
                    </a>

                    <a href="#leaderboard-section" className="nav-item nav-item--link">
                        Leaderboard
                    </a>

                    <a href="#fanchat-section" className="nav-item nav-item--link">
                        Fan Chat
                    </a>

                    <a href="#ask-match-section" className="nav-item nav-item--link">
                        Ask the Match
                    </a>

                    {UPCOMING_MODULES.map(moduleName => (
                        <span
                            key={moduleName}
                            className="nav-item nav-item--upcoming"
                            aria-label={`${moduleName} — upcoming phase`}
                        >
                            <span>{moduleName}</span>
                            <span className="soon-tag">Soon</span>
                        </span>
                    ))}
                </nav>
            </div>
        </header>
    )
}
