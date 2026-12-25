import { memo, useEffect, useState } from 'react'
import { LogOut, ShieldCheck, Trophy, User } from 'lucide-react'

import ConnectionStatus from './ConnectionStatus'

const NAV_SECTIONS = [
    { id: 'scoreboard-section', label: 'Match Centre' },
    { id: 'predictions-section', label: 'Predictions' },
    { id: 'leaderboard-section', label: 'Leaderboard' },
    { id: 'fanchat-section', label: 'Fan Chat' },
    { id: 'ask-match-section', label: 'Ask the Match' }
]

function AppHeader({
    user,
    onLogout,
    connectionState,
    isStale,
    onRetry
}) {
    const [activeSection, setActiveSection] = useState('scoreboard-section')
    const isAdmin = user?.role === 'admin'

    useEffect(() => {
        if (typeof IntersectionObserver === 'undefined') {
            return undefined
        }

        const observer = new IntersectionObserver(
            entries => {
                const visible = entries
                    .filter(entry => entry.isIntersecting)
                    .sort((a, b) => b.intersectionRatio - a.intersectionRatio)
                if (visible.length > 0 && visible[0].target.id) {
                    setActiveSection(visible[0].target.id)
                }
            },
            { rootMargin: '-18% 0px -55% 0px', threshold: [0.15, 0.4] }
        )

        const targets = NAV_SECTIONS.map(item => document.getElementById(item.id)).filter(Boolean)
        targets.forEach(el => observer.observe(el))

        return () => observer.disconnect()
    }, [])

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
                            <p className="brand-subtitle">Live Cricket Match Centre</p>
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
                    {NAV_SECTIONS.map(section => {
                        const isActive = activeSection === section.id
                        return (
                            <a
                                key={section.id}
                                href={`#${section.id}`}
                                className={`nav-item ${isActive ? 'nav-item--active' : 'nav-item--link'}`}
                                aria-current={isActive ? 'location' : undefined}
                                onClick={() => setActiveSection(section.id)}
                            >
                                {section.label}
                            </a>
                        )
                    })}
                </nav>
            </div>
        </header>
    )
}

export default memo(AppHeader)
