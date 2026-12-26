import {
    getMatchBalls as defaultGetMatchBalls,
    getMatches as defaultGetMatches,
    simulateDelivery as defaultSimulateDelivery
} from '../services/api.js'
import {
    advanceContiguousSeq,
    applyCommentaryUpdateToBalls,
    buildMatchWebSocketUrl,
    calculateReconnectDelayMs,
    isNewerMatchState,
    mergeDeliveries,
    normalizeIncomingDeliveryEvent
} from '../utils/cricket.js'

const INITIAL_BALL_WINDOW = 30
const HEARTBEAT_TIMEOUT_MS = 35000
const STALE_THRESHOLD_MS = 12000

export function createLiveMatchController({
    matchId = 'demo',
    api = {
        getMatches: defaultGetMatchBalls ? defaultGetMatches : defaultGetMatches,
        getMatchBalls: defaultGetMatchBalls,
        simulateDelivery: defaultSimulateDelivery
    },
    createWebSocket = url => new WebSocket(url),
    env = import.meta.env || {},
    windowTarget = globalThis.window,
    randomFn = Math.random,
    nowFn = Date.now,
    heartbeatTimeoutMs = HEARTBEAT_TIMEOUT_MS,
    staleThresholdMs = STALE_THRESHOLD_MS,
    onStateChange
}) {
    const state = {
        match: null,
        balls: [],
        latestBall: null,
        leaderboardInvalidation: null,
        latestSummary: null,
        replaySyncCount: 0,
        loading: true,
        initialError: '',
        syncError: '',
        connectionState: 'connecting',
        lastSyncedAt: null,
        isStale: false,
        simulating: false,
        simulateError: '',
        sessionExpired: false
    }

    let disposed = false
    let contiguousSeq = 0
    let reconnectAttempt = 0
    let lastMatchProgressAt = null
    let leaderboardNonce = 0
    let hasOpenedSocketOnce = false
    let isBrowserOffline = Boolean(windowTarget?.navigator && windowTarget.navigator.onLine === false)

    let currentWs = null
    let reconnectTimer = null
    let heartbeatTimer = null
    let staleTimer = null
    let snapshotTimer = null
    let abortController = null
    let gapRecovering = false
    let snapshotRefreshing = false
    const chatListeners = new Set()

    function emit() {
        if (!disposed) {
            onStateChange({ ...state })
        }
    }

    function clearTimer(timerId) {
        if (timerId !== null) {
            clearTimeout(timerId)
        }
        return null
    }

    function closeSocketSafely() {
        const ws = currentWs
        currentWs = null
        if (ws) {
            ws.onopen = null
            ws.onmessage = null
            ws.onerror = null
            ws.onclose = null
            try {
                ws.close()
            } catch {
                // Ignore errors closing sockets that have not opened yet
            }
        }
    }

    function resetHeartbeatWatchdog() {
        heartbeatTimer = clearTimer(heartbeatTimer)
        if (disposed || !currentWs) {
            return
        }

        heartbeatTimer = setTimeout(() => {
            if (disposed || !currentWs) {
                return
            }
            closeSocketSafely()
            scheduleReconnect('Live stream heartbeat timed out.')
        }, heartbeatTimeoutMs)
    }

    async function refreshMatchSnapshot() {
        if (disposed || snapshotRefreshing) {
            return
        }
        snapshotRefreshing = true

        try {
            const matches = await api.getMatches()
            if (disposed || !Array.isArray(matches)) {
                return
            }
            const target = matches.find(item => item.id === matchId) || matches[0] || null
            if (target && isNewerMatchState(state.match, target)) {
                state.match = target
                if ((target.latest_seq || 0) > contiguousSeq && state.balls.length === 0) {
                    contiguousSeq = target.latest_seq
                }
                emit()
            }
        } catch {
            // Non-fatal: snapshot refresh will retry on next reconnect/event
        } finally {
            snapshotRefreshing = false
        }
    }

    function scheduleSnapshotRefresh() {
        if (disposed || snapshotTimer !== null) {
            return
        }
        snapshotTimer = setTimeout(async () => {
            snapshotTimer = null
            await refreshMatchSnapshot()
        }, 120)
    }

    async function recoverSequenceGap() {
        if (disposed || gapRecovering) {
            return
        }
        gapRecovering = true
        const activeId = state.match?.id || matchId

        try {
            const replay = await api.getMatchBalls(activeId, contiguousSeq)
            if (disposed) {
                return
            }
            const recoveredBalls = Array.isArray(replay?.balls) ? replay.balls : []
            if (recoveredBalls.length > 0) {
                state.balls = mergeDeliveries(state.balls, recoveredBalls)
                state.latestBall = recoveredBalls[recoveredBalls.length - 1]
                contiguousSeq = advanceContiguousSeq(contiguousSeq, state.balls)
                lastMatchProgressAt = nowFn()
                state.isStale = false
                state.replaySyncCount += 1
                emit()
                await refreshMatchSnapshot()
            }
        } catch {
            // Keep contiguousSeq unchanged so reconnect replays from last contiguous seq
        } finally {
            gapRecovering = false
        }
    }

    function handleIncomingEvent(payload) {
        const normalized = normalizeIncomingDeliveryEvent(payload)
        if (!normalized || disposed) {
            return
        }

        if (normalized.kind === 'heartbeat') {
            state.lastSyncedAt = nowFn()
            emit()
            return
        }

        if (normalized.kind === 'leaderboard_update') {
            leaderboardNonce += 1
            state.leaderboardInvalidation = {
                nonce: leaderboardNonce,
                event: normalized.event
            }
            state.lastSyncedAt = nowFn()
            emit()
            return
        }

        if (normalized.kind === 'sync_required') {
            const expectedMatchId = state.match?.id || matchId
            if (normalized.match_id && normalized.match_id !== expectedMatchId) {
                return
            }
            state.replaySyncCount += 1
            state.lastSyncedAt = nowFn()
            emit()
            void refreshMatchSnapshot()
            return
        }

        if (normalized.kind === 'chat_message') {
            const expectedMatchId = state.match?.id || matchId
            if (normalized.match_id !== expectedMatchId) {
                return
            }
            state.lastSyncedAt = nowFn()
            for (const listener of Array.from(chatListeners)) {
                try {
                    listener(normalized.message)
                } catch {
                    // Isolate subscriber errors from WebSocket receive loop
                }
            }
            return
        }

        if (normalized.kind === 'commentary_update') {
            const expectedMatchId = state.match?.id || matchId
            if (normalized.event.match_id !== expectedMatchId) {
                return
            }
            state.balls = applyCommentaryUpdateToBalls(state.balls, normalized.event)
            state.lastSyncedAt = nowFn()
            emit()
            return
        }

        if (normalized.kind === 'innings_summary') {
            const expectedMatchId = state.match?.id || matchId
            if (normalized.event.match_id !== expectedMatchId) {
                return
            }
            state.latestSummary = normalized.event
            state.lastSyncedAt = nowFn()
            emit()
            return
        }

        if (normalized.kind === 'error') {
            state.syncError = normalized.detail
            emit()
            return
        }

        if (normalized.kind !== 'ball') {
            return
        }

        const expectedMatchId = state.match?.id || matchId
        if (normalized.ball.match_id !== expectedMatchId) {
            return
        }

        const { seq, ball, match: incomingMatch } = normalized

        state.balls = mergeDeliveries(state.balls, [ball])
        state.latestBall = ball
        state.lastSyncedAt = nowFn()
        lastMatchProgressAt = state.lastSyncedAt
        state.isStale = false
        state.syncError = ''

        if (seq === contiguousSeq + 1) {
            contiguousSeq = advanceContiguousSeq(contiguousSeq, state.balls)
        } else if (seq > contiguousSeq + 1) {
            // Do not advance cursor across missing deliveries; recover via REST replay
            void recoverSequenceGap()
        }

        if (incomingMatch && isNewerMatchState(state.match, incomingMatch)) {
            state.match = incomingMatch
        } else if (!incomingMatch && seq > (state.match?.latest_seq || 0)) {
            scheduleSnapshotRefresh()
        }

        emit()
    }

    function scheduleReconnect(reasonMessage = '') {
        if (disposed) {
            return
        }

        reconnectTimer = clearTimer(reconnectTimer)

        if (isBrowserOffline) {
            state.connectionState = 'offline'
            state.syncError = 'Browser is offline. Waiting for network connection.'
            emit()
            return
        }

        const delayMs = calculateReconnectDelayMs(reconnectAttempt, randomFn)
        reconnectAttempt += 1

        state.connectionState = reconnectAttempt >= 3 ? 'offline' : 'reconnecting'
        if (reasonMessage) {
            state.syncError = reasonMessage
        }
        emit()

        reconnectTimer = setTimeout(() => {
            reconnectTimer = null
            connectWebSocket()
        }, delayMs)
    }

    function connectWebSocket() {
        if (disposed || !state.match) {
            return
        }

        if (isBrowserOffline) {
            state.connectionState = 'offline'
            emit()
            return
        }

        reconnectTimer = clearTimer(reconnectTimer)
        closeSocketSafely()

        if (state.connectionState !== 'live') {
            state.connectionState = reconnectAttempt > 0 ? 'reconnecting' : 'connecting'
            emit()
        }

        const url = buildMatchWebSocketUrl(
            state.match.id,
            contiguousSeq,
            env,
            windowTarget?.location
        )

        const ws = createWebSocket(url)
        currentWs = ws

        ws.onopen = () => {
            if (disposed || ws !== currentWs) {
                return
            }
            const isReconnect = hasOpenedSocketOnce
            hasOpenedSocketOnce = true
            reconnectAttempt = 0
            state.connectionState = 'live'
            state.initialError = ''
            state.syncError = ''
            state.lastSyncedAt = nowFn()
            if (isReconnect) {
                state.replaySyncCount += 1
            }
            resetHeartbeatWatchdog()
            emit()
        }

        ws.onmessage = event => {
            if (disposed || ws !== currentWs) {
                return
            }
            resetHeartbeatWatchdog()

            let parsed
            try {
                parsed = typeof event.data === 'string'
                    ? JSON.parse(event.data)
                    : event.data
            } catch {
                return
            }

            handleIncomingEvent(parsed)
        }

        ws.onerror = () => {
            if (disposed || ws !== currentWs) {
                return
            }
            if (state.connectionState === 'live') {
                state.syncError = 'Live connection interrupted.'
                emit()
            }
        }

        ws.onclose = () => {
            if (disposed || ws !== currentWs) {
                return
            }
            heartbeatTimer = clearTimer(heartbeatTimer)
            currentWs = null
            scheduleReconnect('Connection lost. Reconnecting...')
        }
    }

    async function loadInitialState() {
        if (disposed) {
            return
        }

        if (abortController) {
            abortController.abort()
        }
        const controller = new AbortController()
        abortController = controller

        state.loading = !state.match
        state.connectionState = 'connecting'
        state.initialError = ''
        emit()

        try {
            const matches = await api.getMatches({ signal: controller.signal })
            if (disposed) {
                return
            }

            const targetMatch = Array.isArray(matches)
                ? (matches.find(item => item.id === matchId) || matches[0] || null)
                : null

            if (!targetMatch) {
                state.match = null
                state.balls = []
                contiguousSeq = 0
                state.loading = false
                state.connectionState = 'offline'
                emit()
                return
            }

            const initialSince = Math.max(
                0,
                (targetMatch.latest_seq || 0) - INITIAL_BALL_WINDOW
            )
            const replay = await api.getMatchBalls(targetMatch.id, initialSince, {
                signal: controller.signal
            })
            if (disposed) {
                return
            }

            const incomingBalls = Array.isArray(replay?.balls) ? replay.balls : []
            const merged = mergeDeliveries([], incomingBalls)
            const maxBallSeq = merged.reduce((max, item) => Math.max(max, item.seq || 0), 0)

            let resolvedMatch = targetMatch
            if (maxBallSeq > (targetMatch.latest_seq || 0)) {
                const refreshed = await api.getMatches({ signal: controller.signal })
                if (disposed) {
                    return
                }
                const newer = Array.isArray(refreshed)
                    ? refreshed.find(item => item.id === targetMatch.id)
                    : null
                if (newer && isNewerMatchState(resolvedMatch, newer)) {
                    resolvedMatch = newer
                }
            }

            state.match = resolvedMatch
            state.balls = merged

            if (merged.length > 0) {
                const firstSeq = merged[0].seq
                contiguousSeq = advanceContiguousSeq(firstSeq - 1, merged)
            } else {
                contiguousSeq = resolvedMatch.latest_seq || 0
            }

            state.loading = false
            state.initialError = ''
            state.syncError = ''
            state.lastSyncedAt = nowFn()
            lastMatchProgressAt = state.lastSyncedAt
            state.isStale = false
            emit()

            connectWebSocket()
        } catch (error) {
            if (error?.name === 'AbortError' || disposed) {
                return
            }
            state.loading = false
            const message = error?.message || 'Unable to load live match.'
            if (!state.match) {
                state.initialError = message
                state.connectionState = 'offline'
            } else {
                state.syncError = message
                state.connectionState = 'offline'
            }
            emit()
        } finally {
            if (abortController === controller) {
                abortController = null
            }
        }
    }

    function handleOnline() {
        isBrowserOffline = false
        reconnectAttempt = 0
        if (disposed) {
            return
        }
        if (!state.match) {
            void loadInitialState()
        } else {
            connectWebSocket()
        }
    }

    function handleOffline() {
        isBrowserOffline = true
        if (disposed) {
            return
        }
        reconnectTimer = clearTimer(reconnectTimer)
        heartbeatTimer = clearTimer(heartbeatTimer)
        closeSocketSafely()
        state.connectionState = 'offline'
        state.syncError = 'Browser is offline. Waiting for network connection.'
        emit()
    }

    function start() {
        if (windowTarget?.addEventListener) {
            windowTarget.addEventListener('online', handleOnline)
            windowTarget.addEventListener('offline', handleOffline)
        }

        staleTimer = setInterval(() => {
            if (disposed || !state.match) {
                return
            }
            const disconnected = state.connectionState !== 'live'
            const elapsedSinceBall = lastMatchProgressAt !== null
                ? nowFn() - lastMatchProgressAt
                : 0
            const nextStale = state.match.status === 'live' &&
                (disconnected || elapsedSinceBall > staleThresholdMs)

            if (nextStale !== state.isStale) {
                state.isStale = nextStale
                emit()
            }
        }, 2000)

        void loadInitialState()
    }

    async function retry() {
        reconnectAttempt = 0
        state.syncError = ''
        if (!state.match) {
            await loadInitialState()
            return
        }
        await recoverSequenceGap()
        connectWebSocket()
    }

    async function triggerSimulate(token) {
        const activeMatchId = state.match?.id || matchId
        if (!token) {
            state.sessionExpired = true
            state.simulateError = 'Your session has expired. Please sign in again.'
            emit()
            return
        }

        state.simulating = true
        state.simulateError = ''
        emit()

        try {
            const eventPayload = await api.simulateDelivery(activeMatchId, token)
            if (disposed) {
                return
            }
            handleIncomingEvent(eventPayload)
        } catch (error) {
            if (disposed) {
                return
            }
            if (error?.status === 401) {
                state.sessionExpired = true
                state.simulateError = 'Your session has expired. Please sign in again.'
            } else if (error?.status === 403) {
                state.simulateError = 'Administrator access is required to simulate deliveries.'
            } else if (error?.status === 503) {
                state.simulateError = 'Simulator is temporarily busy. Please retry.'
            } else {
                state.simulateError = error?.message || 'Unable to simulate delivery.'
            }
        } finally {
            if (!disposed) {
                state.simulating = false
                emit()
            }
        }
    }

    function dispose() {
        disposed = true
        reconnectTimer = clearTimer(reconnectTimer)
        heartbeatTimer = clearTimer(heartbeatTimer)
        snapshotTimer = clearTimer(snapshotTimer)
        if (staleTimer !== null) {
            clearInterval(staleTimer)
            staleTimer = null
        }
        if (abortController) {
            abortController.abort()
            abortController = null
        }
        if (windowTarget?.removeEventListener) {
            windowTarget.removeEventListener('online', handleOnline)
            windowTarget.removeEventListener('offline', handleOffline)
        }
        chatListeners.clear()
        closeSocketSafely()
    }

    function subscribeChatMessages(listener) {
        if (typeof listener !== 'function' || disposed) {
            return () => {}
        }
        chatListeners.add(listener)
        return () => {
            chatListeners.delete(listener)
        }
    }

    return {
        start,
        retry,
        triggerSimulate,
        handleIncomingEvent,
        subscribeChatMessages,
        dispose,
        getContiguousSeq: () => contiguousSeq,
        getSnapshot: () => ({ ...state })
    }
}
