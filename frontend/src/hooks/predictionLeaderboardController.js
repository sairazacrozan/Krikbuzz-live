import {
    getMatchLeaderboard as defaultGetMatchLeaderboard,
    getMyPredictions as defaultGetMyPredictions,
    getPersonalLeaderboardStats as defaultGetPersonalLeaderboardStats,
    getPredictionEligibility as defaultGetPredictionEligibility,
    submitPrediction as defaultSubmitPrediction
} from '../services/api.js'
import {
    applyBallStartToEligibility,
    toDisplayOverNumber
} from '../utils/cricket.js'

const DEFAULT_PAGE_SIZE = 20
const DEFAULT_DEBOUNCE_MS = 160

function isValidScopedResponse(responseCycleId, activeCycleId, pinnedCycleId) {
    if (pinnedCycleId != null) {
        return responseCycleId === pinnedCycleId
    }
    if (activeCycleId == null || responseCycleId == null) {
        return true
    }
    return responseCycleId >= activeCycleId
}

export function createPredictionLeaderboardController({
    matchId = 'demo',
    token = null,
    api = {
        submitPrediction: defaultSubmitPrediction,
        getMyPredictions: defaultGetMyPredictions,
        getPredictionEligibility: defaultGetPredictionEligibility,
        getMatchLeaderboard: defaultGetMatchLeaderboard,
        getPersonalLeaderboardStats: defaultGetPersonalLeaderboardStats
    },
    debounceMs = DEFAULT_DEBOUNCE_MS,
    pageSize = DEFAULT_PAGE_SIZE,
    onStateChange
}) {
    const state = {
        eligibility: null,
        eligibilityLoading: Boolean(token),
        eligibilityError: '',
        predictions: [],
        predictionsCycleId: null,
        currentMatchCycleId: null,
        predictionsLoading: Boolean(token),
        predictionsError: '',
        personalStats: null,
        statsLoading: Boolean(token),
        statsError: '',
        leaderboard: null,
        leaderboardLoading: true,
        leaderboardError: '',
        selectedLeaderboardCycleId: null,
        selectedPredictionsCycleId: null,
        leaderboardPage: 1,
        leaderboardPageSize: pageSize,
        submitting: false,
        submitError: '',
        submitSuccess: '',
        authExpired: false,
        lastAnnouncement: ''
    }

    let disposed = false
    let activeToken = token
    let currentInnings = null
    let currentMatchStatus = null
    let lastObservedBallKey = ''
    let lastHandledInvalidationNonce = 0
    let lastHandledReplaySyncCount = 0

    let eligGen = 0
    let predGen = 0
    let statsGen = 0
    let lbGen = 0

    const abortControllers = {
        eligibility: null,
        predictions: null,
        stats: null,
        leaderboard: null
    }

    // Track started/closed overs per `${cycleId}:${innings}` so older slow REST eligibility
    // responses never reopen an over that already had a delivery (wide, no-ball, or legal).
    const closedOversByScope = new Map()

    let debounceTimer = null
    let syncInFlight = false
    let rerunAfterFlush = false
    const pendingSyncFlags = {
        eligibility: false,
        leaderboard: false,
        stats: false,
        predictions: false
    }

    function emit() {
        if (!disposed) {
            onStateChange({ ...state })
        }
    }

    function recordClosedOver(cycleId, innings, overNumber) {
        if (!Number.isInteger(cycleId) || !Number.isInteger(innings) || !Number.isInteger(overNumber)) {
            return false
        }
        const key = `${cycleId}:${innings}`
        let set = closedOversByScope.get(key)
        if (!set) {
            set = new Set()
            closedOversByScope.set(key, set)
        }
        const isNew = !set.has(overNumber)
        set.add(overNumber)
        return isNew
    }

    function sanitizeEligibilityWithClosedOvers(rawEligibility) {
        if (!rawEligibility) {
            return null
        }
        const key = `${rawEligibility.match_cycle_id}:${rawEligibility.current_innings}`
        const closedSet = closedOversByScope.get(key)
        if (!closedSet || closedSet.size === 0) {
            return rawEligibility
        }

        const startedSet = new Set([
            ...(Array.isArray(rawEligibility.started_overs) ? rawEligibility.started_overs : []),
            ...closedSet
        ])
        const nextStarted = Array.from(startedSet).sort((a, b) => a - b)
        const nextAvailable = (Array.isArray(rawEligibility.available_overs) ? rawEligibility.available_overs : [])
            .filter(over => !closedSet.has(over))
        const nextOver = nextAvailable.length > 0 ? nextAvailable[0] : null
        const canPredict = rawEligibility.match_status !== 'completed' && nextOver !== null

        return {
            ...rawEligibility,
            started_overs: nextStarted,
            available_overs: nextAvailable,
            next_available_over: nextOver,
            can_predict: canPredict,
            reason: canPredict
                ? null
                : rawEligibility.reason || 'No open overs remaining in the current innings.'
        }
    }

    function startScopedRequest(key) {
        if (abortControllers[key]) {
            abortControllers[key].abort()
        }
        const controller = new AbortController()
        abortControllers[key] = controller
        return controller
    }

    function clearScopedRequest(key, controller) {
        if (abortControllers[key] === controller) {
            abortControllers[key] = null
        }
    }

    async function refreshEligibility() {
        if (disposed || !activeToken) {
            state.eligibilityLoading = false
            emit()
            return
        }

        const reqGen = ++eligGen
        const controller = startScopedRequest('eligibility')
        state.eligibilityLoading = !state.eligibility
        state.eligibilityError = ''
        emit()

        try {
            const raw = await api.getPredictionEligibility(matchId, activeToken, {
                signal: controller.signal
            })
            if (disposed || reqGen !== eligGen) {
                return
            }
            if (
                state.currentMatchCycleId != null &&
                raw?.match_cycle_id != null &&
                raw.match_cycle_id < state.currentMatchCycleId
            ) {
                return
            }
            state.eligibility = sanitizeEligibilityWithClosedOvers(raw)
            state.eligibilityError = ''
        } catch (error) {
            if (error?.name === 'AbortError' || disposed || reqGen !== eligGen) {
                return
            }
            if (error?.status === 401) {
                state.authExpired = true
            }
            state.eligibilityError = error?.message || 'Unable to load prediction availability.'
        } finally {
            clearScopedRequest('eligibility', controller)
            if (!disposed && reqGen === eligGen) {
                state.eligibilityLoading = false
                emit()
            }
        }
    }

    async function refreshMyPredictions() {
        if (disposed || !activeToken) {
            state.predictionsLoading = false
            emit()
            return
        }

        const reqGen = ++predGen
        const pinnedCycle = state.selectedPredictionsCycleId
        const controller = startScopedRequest('predictions')
        state.predictionsLoading = true
        state.predictionsError = ''
        emit()

        try {
            const data = await api.getMyPredictions(matchId, activeToken, {
                matchCycleId: pinnedCycle,
                signal: controller.signal
            })
            if (disposed || reqGen !== predGen) {
                return
            }
            const responseCycle = data?.predictions?.[0]?.match_cycle_id ?? (
                pinnedCycle ?? data?.current_match_cycle_id
            )
            if (!isValidScopedResponse(responseCycle, state.currentMatchCycleId, pinnedCycle)) {
                return
            }
            state.predictions = Array.isArray(data?.predictions) ? data.predictions : []
            state.predictionsCycleId = pinnedCycle ?? data?.current_match_cycle_id ?? state.currentMatchCycleId
            if (pinnedCycle == null && data?.current_match_cycle_id != null) {
                state.currentMatchCycleId = Math.max(
                    state.currentMatchCycleId || 0,
                    data.current_match_cycle_id
                )
            }
            state.predictionsError = ''
        } catch (error) {
            if (error?.name === 'AbortError' || disposed || reqGen !== predGen) {
                return
            }
            if (error?.status === 401) {
                state.authExpired = true
            }
            state.predictionsError = error?.message || 'Unable to load your predictions.'
        } finally {
            clearScopedRequest('predictions', controller)
            if (!disposed && reqGen === predGen) {
                state.predictionsLoading = false
                emit()
            }
        }
    }

    async function refreshPersonalStats() {
        if (disposed || !activeToken) {
            state.statsLoading = false
            emit()
            return
        }

        const reqGen = ++statsGen
        const pinnedCycle = state.selectedLeaderboardCycleId
        const controller = startScopedRequest('stats')
        state.statsLoading = !state.personalStats
        state.statsError = ''
        emit()

        try {
            const data = await api.getPersonalLeaderboardStats(matchId, activeToken, {
                matchCycleId: pinnedCycle,
                signal: controller.signal
            })
            if (disposed || reqGen !== statsGen) {
                return
            }
            if (!isValidScopedResponse(data?.match_cycle_id, state.currentMatchCycleId, pinnedCycle)) {
                return
            }
            state.personalStats = data
            state.statsError = ''
        } catch (error) {
            if (error?.name === 'AbortError' || disposed || reqGen !== statsGen) {
                return
            }
            if (error?.status === 401) {
                state.authExpired = true
            }
            state.statsError = error?.message || 'Unable to load personal stats.'
        } finally {
            clearScopedRequest('stats', controller)
            if (!disposed && reqGen === statsGen) {
                state.statsLoading = false
                emit()
            }
        }
    }

    async function refreshLeaderboard() {
        if (disposed) {
            return
        }

        const reqGen = ++lbGen
        const pinnedCycle = state.selectedLeaderboardCycleId
        const requestedPage = state.leaderboardPage
        const controller = startScopedRequest('leaderboard')
        state.leaderboardLoading = true
        state.leaderboardError = ''
        emit()

        try {
            const data = await api.getMatchLeaderboard(matchId, {
                matchCycleId: pinnedCycle,
                page: requestedPage,
                pageSize: state.leaderboardPageSize,
                signal: controller.signal
            })
            if (disposed || reqGen !== lbGen) {
                return
            }
            if (!isValidScopedResponse(data?.match_cycle_id, state.currentMatchCycleId, pinnedCycle)) {
                return
            }
            state.leaderboard = data
            state.leaderboardError = ''
        } catch (error) {
            if (error?.name === 'AbortError' || disposed || reqGen !== lbGen) {
                return
            }
            state.leaderboardError = error?.message || 'Unable to load live leaderboard.'
        } finally {
            clearScopedRequest('leaderboard', controller)
            if (!disposed && reqGen === lbGen) {
                state.leaderboardLoading = false
                emit()
            }
        }
    }

    async function flushScheduledSync() {
        if (disposed) {
            return
        }
        if (syncInFlight) {
            rerunAfterFlush = true
            return
        }

        syncInFlight = true
        const tasks = []
        if (pendingSyncFlags.eligibility) {
            pendingSyncFlags.eligibility = false
            tasks.push(refreshEligibility())
        }
        if (pendingSyncFlags.leaderboard) {
            pendingSyncFlags.leaderboard = false
            tasks.push(refreshLeaderboard())
        }
        if (pendingSyncFlags.stats) {
            pendingSyncFlags.stats = false
            tasks.push(refreshPersonalStats())
        }
        if (pendingSyncFlags.predictions) {
            pendingSyncFlags.predictions = false
            tasks.push(refreshMyPredictions())
        }

        try {
            await Promise.allSettled(tasks)
        } finally {
            syncInFlight = false
            if (!disposed && rerunAfterFlush) {
                rerunAfterFlush = false
                if (
                    pendingSyncFlags.eligibility ||
                    pendingSyncFlags.leaderboard ||
                    pendingSyncFlags.stats ||
                    pendingSyncFlags.predictions
                ) {
                    void flushScheduledSync()
                }
            }
        }
    }

    function scheduleSync(flags = {}, customDelayMs = debounceMs) {
        if (disposed) {
            return
        }
        if (flags.eligibility) pendingSyncFlags.eligibility = true
        if (flags.leaderboard) pendingSyncFlags.leaderboard = true
        if (flags.stats) pendingSyncFlags.stats = true
        if (flags.predictions) pendingSyncFlags.predictions = true

        if (debounceTimer !== null) {
            clearTimeout(debounceTimer)
        }
        debounceTimer = setTimeout(() => {
            debounceTimer = null
            void flushScheduledSync()
        }, customDelayMs)
    }

    function start() {
        if (disposed) {
            return
        }
        void Promise.allSettled([
            refreshLeaderboard(),
            refreshEligibility(),
            refreshMyPredictions(),
            refreshPersonalStats()
        ])
    }

    function setToken(nextToken) {
        if (nextToken === activeToken || disposed) {
            return
        }
        activeToken = nextToken
        state.authExpired = false
        if (activeToken) {
            void Promise.allSettled([
                refreshEligibility(),
                refreshMyPredictions(),
                refreshPersonalStats()
            ])
        } else {
            state.eligibility = null
            state.predictions = []
            state.personalStats = null
            emit()
        }
    }

    function observeLiveState({
        match,
        latestBall,
        leaderboardInvalidation,
        replaySyncCount
    }) {
        if (disposed) {
            return
        }

        let needElig = false
        let needPostScore = false

        if (match && typeof match.match_cycle_id === 'number') {
            const prevCycle = state.currentMatchCycleId
            const prevInnings = currentInnings
            const prevStatus = currentMatchStatus

            if (prevCycle !== null && match.match_cycle_id > prevCycle) {
                state.currentMatchCycleId = match.match_cycle_id
                if (state.selectedLeaderboardCycleId == null) {
                    state.leaderboardPage = 1
                }
                state.submitSuccess = ''
                state.submitError = ''
                needElig = true
                needPostScore = true
            } else if (prevCycle === null) {
                state.currentMatchCycleId = match.match_cycle_id
            }

            if (prevInnings !== null && match.current_innings !== prevInnings) {
                needElig = true
            }
            if (prevStatus !== null && match.status !== prevStatus) {
                needElig = true
            }

            currentInnings = match.current_innings
            currentMatchStatus = match.status
        }

        if (latestBall && typeof latestBall.seq === 'number') {
            const ballKey = `${latestBall.match_id}:${latestBall.seq}:${latestBall.over_number}`
            if (ballKey !== lastObservedBallKey) {
                lastObservedBallKey = ballKey
                const isNewlyStartedOver = recordClosedOver(
                    latestBall.match_cycle_id,
                    latestBall.innings,
                    latestBall.over_number
                )

                if (state.eligibility) {
                    const updatedEligibility = applyBallStartToEligibility(
                        state.eligibility,
                        latestBall
                    )
                    if (updatedEligibility !== state.eligibility) {
                        state.eligibility = updatedEligibility
                        emit()
                    }
                }

                // Fetch eligibility when a new over starts (including wide/no-ball) or innings shifts,
                // never on ordinary mid-over deliveries 2..6.
                if (
                    isNewlyStartedOver ||
                    (state.eligibility &&
                        (latestBall.innings !== state.eligibility.current_innings ||
                            latestBall.match_cycle_id !== state.eligibility.match_cycle_id))
                ) {
                    needElig = true
                }
            }
        }

        if (
            leaderboardInvalidation &&
            leaderboardInvalidation.nonce > lastHandledInvalidationNonce
        ) {
            lastHandledInvalidationNonce = leaderboardInvalidation.nonce
            const evt = leaderboardInvalidation.event || {}
            if (evt.reason === 'new_match_cycle') {
                if (typeof evt.match_cycle_id === 'number') {
                    state.currentMatchCycleId = Math.max(
                        state.currentMatchCycleId || 0,
                        evt.match_cycle_id
                    )
                }
                if (state.selectedLeaderboardCycleId == null) {
                    state.leaderboardPage = 1
                }
                state.lastAnnouncement = `Match Cycle #${evt.match_cycle_id} started. Live leaderboard reset.`
                needElig = true
            } else if (typeof evt.over_number === 'number') {
                state.lastAnnouncement = `Over ${toDisplayOverNumber(evt.over_number)} scored. Leaderboard updated.`
                if (evt.reason === 'innings_completed') {
                    needElig = true
                }
            }
            needPostScore = true
            emit()
        }

        if (
            typeof replaySyncCount === 'number' &&
            replaySyncCount > lastHandledReplaySyncCount
        ) {
            lastHandledReplaySyncCount = replaySyncCount
            needElig = true
            needPostScore = true
        }

        if (needElig || needPostScore) {
            scheduleSync({
                eligibility: needElig,
                leaderboard: needPostScore,
                stats: needPostScore,
                predictions: needPostScore
            })
        }
    }

    async function handleSubmitPrediction({ innings, over, bucket }) {
        if (disposed || state.submitting) {
            return false
        }

        if (!activeToken) {
            state.authExpired = true
            state.submitError = 'Your session has expired. Please sign in again.'
            emit()
            return false
        }

        if (!state.eligibility?.available_overs?.includes(over)) {
            state.submitError = `Over ${toDisplayOverNumber(over)} is no longer open for prediction.`
            void refreshEligibility()
            emit()
            return false
        }

        state.submitting = true
        state.submitError = ''
        state.submitSuccess = ''
        emit()

        try {
            const created = await api.submitPrediction(
                matchId,
                { innings, over, bucket },
                activeToken
            )
            if (disposed) {
                return false
            }

            const humanOver = toDisplayOverNumber(created.over_number)
            state.submitSuccess =
                `Prediction locked for Innings ${created.innings}, Over ${humanOver} (${created.bucket}). Pending over completion.`

            if (state.eligibility && state.eligibility.current_innings === created.innings) {
                const nextPredicted = Array.from(
                    new Set([...(state.eligibility.predicted_overs || []), created.over_number])
                ).sort((a, b) => a - b)
                const nextAvailable = (state.eligibility.available_overs || []).filter(
                    item => item !== created.over_number
                )
                const nextOver = nextAvailable.length > 0 ? nextAvailable[0] : null
                state.eligibility = {
                    ...state.eligibility,
                    predicted_overs: nextPredicted,
                    available_overs: nextAvailable,
                    next_available_over: nextOver,
                    can_predict: nextOver !== null && state.eligibility.match_status !== 'completed'
                }
            }

            emit()
            void Promise.allSettled([
                refreshEligibility(),
                refreshMyPredictions(),
                refreshPersonalStats()
            ])
            return true
        } catch (error) {
            if (disposed) {
                return false
            }
            if (error?.status === 401) {
                state.authExpired = true
                state.submitError = 'Your session has expired. Please sign in again.'
            } else if (error?.status === 409) {
                const detail = error?.message || 'Prediction window closed for this over.'
                state.submitError = detail
                if (/started|completed|closed/i.test(detail)) {
                    recordClosedOver(
                        state.eligibility?.match_cycle_id ?? state.currentMatchCycleId,
                        innings,
                        over
                    )
                }
                void Promise.allSettled([refreshEligibility(), refreshMyPredictions()])
            } else {
                state.submitError = error?.message || 'Unable to submit prediction right now.'
            }
            return false
        } finally {
            if (!disposed) {
                state.submitting = false
                emit()
            }
        }
    }

    function setLeaderboardPage(nextPage) {
        const safePage = Math.max(1, Number(nextPage) || 1)
        if (safePage === state.leaderboardPage) {
            return
        }
        state.leaderboardPage = safePage
        emit()
        void refreshLeaderboard()
    }

    function setLeaderboardCycle(cycleIdOrNull) {
        const normalized = cycleIdOrNull == null ? null : Math.max(1, Number(cycleIdOrNull))
        if (normalized === state.selectedLeaderboardCycleId) {
            return
        }
        state.selectedLeaderboardCycleId = normalized
        state.leaderboardPage = 1
        emit()
        void Promise.allSettled([refreshLeaderboard(), refreshPersonalStats()])
    }

    function setPredictionsCycle(cycleIdOrNull) {
        const normalized = cycleIdOrNull == null ? null : Math.max(1, Number(cycleIdOrNull))
        if (normalized === state.selectedPredictionsCycleId) {
            return
        }
        state.selectedPredictionsCycleId = normalized
        emit()
        void refreshMyPredictions()
    }

    function refreshAllLeaderboardData() {
        return Promise.allSettled([
            refreshLeaderboard(),
            refreshPersonalStats(),
            refreshMyPredictions()
        ])
    }

    function clearSubmissionNotice() {
        if (state.submitError || state.submitSuccess) {
            state.submitError = ''
            state.submitSuccess = ''
            emit()
        }
    }

    function dispose() {
        disposed = true
        if (debounceTimer !== null) {
            clearTimeout(debounceTimer)
            debounceTimer = null
        }
        Object.keys(abortControllers).forEach(key => {
            if (abortControllers[key]) {
                abortControllers[key].abort()
                abortControllers[key] = null
            }
        })
    }

    return {
        start,
        dispose,
        setToken,
        observeLiveState,
        submitPrediction: handleSubmitPrediction,
        setLeaderboardPage,
        setLeaderboardCycle,
        setPredictionsCycle,
        refreshEligibility,
        refreshLeaderboard: refreshAllLeaderboardData,
        clearSubmissionNotice,
        getSnapshot: () => ({ ...state })
    }
}
