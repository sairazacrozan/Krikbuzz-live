import AdminControls from '../components/AdminControls'
import AppHeader from '../components/AppHeader'
import BallFeed from '../components/BallFeed'
import LiveLeaderboard from '../components/LiveLeaderboard'
import LiveScoreboard from '../components/LiveScoreboard'
import MyPredictions from '../components/MyPredictions'
import PersonalPredictionStats from '../components/PersonalPredictionStats'
import PredictionPanel from '../components/PredictionPanel'
import RecentDeliveries from '../components/RecentDeliveries'
import { useAuth } from '../context/useAuth'
import { useLiveMatch } from '../hooks/useLiveMatch'
import { usePredictionLeaderboard } from '../hooks/usePredictionLeaderboard'

export default function Dashboard() {
    const { user, token, logout } = useAuth()
    const {
        match,
        balls,
        latestBall,
        leaderboardInvalidation,
        replaySyncCount,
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

    const {
        eligibility,
        eligibilityLoading,
        eligibilityError,
        predictions,
        predictionsCycleId,
        currentMatchCycleId,
        predictionsLoading,
        predictionsError,
        personalStats,
        statsLoading,
        statsError,
        leaderboard,
        leaderboardLoading,
        leaderboardError,
        selectedLeaderboardCycleId,
        selectedPredictionsCycleId,
        leaderboardPage,
        submitting,
        submitError,
        submitSuccess,
        authExpired,
        lastAnnouncement,
        submitPrediction,
        setLeaderboardPage,
        setLeaderboardCycle,
        setPredictionsCycle,
        refreshLeaderboard,
        refreshEligibility,
        clearSubmissionNotice
    } = usePredictionLeaderboard({
        matchId: 'demo',
        token,
        match,
        latestBall,
        leaderboardInvalidation,
        replaySyncCount
    })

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
                <div id="scoreboard-section" className="match-centre-grid">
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

                <div className="play-centre-grid">
                    <div className="play-primary-column">
                        <PredictionPanel
                            match={match}
                            eligibility={eligibility}
                            loading={eligibilityLoading}
                            error={eligibilityError}
                            submitting={submitting}
                            submitError={submitError}
                            submitSuccess={submitSuccess}
                            authExpired={authExpired}
                            onSubmit={submitPrediction}
                            onRetryEligibility={refreshEligibility}
                            onSignOut={logout}
                            onClearNotice={clearSubmissionNotice}
                        />

                        <PersonalPredictionStats
                            stats={personalStats}
                            loading={statsLoading}
                            error={statsError}
                            authExpired={authExpired}
                            lastAnnouncement={lastAnnouncement}
                            onRetry={refreshLeaderboard}
                            onSignOut={logout}
                        />

                        <MyPredictions
                            predictions={predictions}
                            predictionsCycleId={predictionsCycleId}
                            currentMatchCycleId={currentMatchCycleId ?? match?.match_cycle_id}
                            selectedCycleId={selectedPredictionsCycleId}
                            loading={predictionsLoading}
                            error={predictionsError}
                            authExpired={authExpired}
                            onSelectCycle={setPredictionsCycle}
                            onRetry={refreshLeaderboard}
                            onSignOut={logout}
                        />
                    </div>

                    <div className="play-secondary-column">
                        <LiveLeaderboard
                            leaderboard={leaderboard}
                            personalStats={personalStats}
                            currentUserId={user?.id}
                            currentMatchCycleId={currentMatchCycleId ?? match?.match_cycle_id}
                            selectedCycleId={selectedLeaderboardCycleId}
                            page={leaderboardPage}
                            loading={leaderboardLoading}
                            error={leaderboardError}
                            onSelectCycle={setLeaderboardCycle}
                            onPageChange={setLeaderboardPage}
                            onRefresh={refreshLeaderboard}
                        />
                    </div>
                </div>
            </main>
        </div>
    )
}
