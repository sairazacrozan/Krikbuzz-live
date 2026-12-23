import AdminControls from '../components/AdminControls'
import AppHeader from '../components/AppHeader'
import BallFeed from '../components/BallFeed'
import LiveScoreboard from '../components/LiveScoreboard'
import RecentDeliveries from '../components/RecentDeliveries'
import { useAuth } from '../context/useAuth'
import { useLiveMatch } from '../hooks/useLiveMatch'

export default function Dashboard() {
    const { user, token, logout } = useAuth()
    const {
        match,
        balls,
        loading,
        initialError,
        syncError,
        connectionState,
        isStale,
        simulating,
        simulateError,
        sessionExpired,
        retry,
        triggerSimulate
    } = useLiveMatch('demo')

    const isAdmin = user?.role === 'admin'

    return (
        <div className="dashboard-shell">
            <AppHeader
                user={user}
                onLogout={logout}
                connectionState={connectionState}
                isStale={isStale}
                onRetry={retry}
            />

            <main className="match-centre-main">
                <div className="match-centre-grid">
                    <div className="match-primary-column">
                        <LiveScoreboard
                            match={match}
                            loading={loading}
                            initialError={initialError}
                            syncError={syncError}
                            isStale={isStale}
                            onRetry={retry}
                        />

                        <RecentDeliveries
                            balls={balls}
                            match={match}
                            loading={loading}
                        />

                        <AdminControls
                            isAdmin={isAdmin}
                            simulating={simulating}
                            simulateError={simulateError}
                            sessionExpired={sessionExpired}
                            onSimulate={() => triggerSimulate(token)}
                            onSignOut={logout}
                        />
                    </div>

                    <div className="match-feed-column">
                        <BallFeed
                            balls={balls}
                            match={match}
                            loading={loading}
                        />
                    </div>
                </div>
            </main>
        </div>
    )
}
