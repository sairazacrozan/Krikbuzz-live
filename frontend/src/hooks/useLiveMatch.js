import { useCallback, useEffect, useRef, useState } from 'react'

import {
    getMatchBalls,
    getMatches,
    simulateDelivery
} from '../services/api'
import {
    mergeDeliveries,
    normalizeIncomingDeliveryEvent
} from '../utils/cricket'

const INITIAL_BALL_WINDOW = 30
const POLL_INTERVAL_MS = 2000
const MAX_BACKOFF_MS = 10000
const STALE_THRESHOLD_MS = 8000

function isNewerMatchState(currentMatch, candidateMatch) {
    if (!candidateMatch) {
        return false
    }

    if (!currentMatch) {
        return true
    }

    if (candidateMatch.match_cycle_id !== currentMatch.match_cycle_id) {
        return candidateMatch.match_cycle_id > currentMatch.match_cycle_id
    }

    if (candidateMatch.latest_seq !== currentMatch.latest_seq) {
        return candidateMatch.latest_seq > currentMatch.latest_seq
    }

    return true
}

export function useLiveMatch(matchId = 'demo') {
    const [match, setMatch] = useState(null)
    const [balls, setBalls] = useState([])
    const [loading, setLoading] = useState(true)
    const [initialError, setInitialError] = useState('')
    const [syncError, setSyncError] = useState('')
    const [connectionState, setConnectionState] = useState('connecting')
    const [lastSyncedAt, setLastSyncedAt] = useState(null)
    const [isStale, setIsStale] = useState(false)
    const [simulating, setSimulating] = useState(false)
    const [simulateError, setSimulateError] = useState('')
    const [sessionExpired, setSessionExpired] = useState(false)

    const matchRef = useRef(null)
    const latestSeqRef = useRef(0)
    const inFlightRef = useRef(false)
    const failuresRef = useRef(0)
    const timerRef = useRef(null)
    const abortControllerRef = useRef(null)
    const mountedRef = useRef(true)

    const applyIncomingEvent = useCallback(payload => {
        const normalized = normalizeIncomingDeliveryEvent(payload)
        if (!normalized) {
            return
        }

        const { seq, ball, match: incomingMatch } = normalized

        if (ball) {
            setBalls(prev => mergeDeliveries(prev, [ball]))
        }

        if (Number.isInteger(seq) && seq > latestSeqRef.current) {
            latestSeqRef.current = seq
        }

        if (incomingMatch && isNewerMatchState(matchRef.current, incomingMatch)) {
            matchRef.current = incomingMatch
            setMatch(incomingMatch)
        }
    }, [])

    const syncMatchState = useCallback(async ({ isInitial = false } = {}) => {
        if (inFlightRef.current || !mountedRef.current) {
            return
        }

        inFlightRef.current = true
        const controller = new AbortController()
        abortControllerRef.current = controller

        try {
            const matches = await getMatches({ signal: controller.signal })
            if (!mountedRef.current) {
                return
            }

            const targetMatch = Array.isArray(matches)
                ? (matches.find(item => item.id === matchId) || matches[0] || null)
                : null

            if (!targetMatch) {
                matchRef.current = null
                setMatch(null)
                setBalls([])
                latestSeqRef.current = 0
                setInitialError('')
                setSyncError('')
                setConnectionState('live')
                setLastSyncedAt(Date.now())
                setIsStale(false)
                failuresRef.current = 0
                return
            }

            const since = isInitial
                ? Math.max(0, (targetMatch.latest_seq || 0) - INITIAL_BALL_WINDOW)
                : latestSeqRef.current

            const replay = await getMatchBalls(targetMatch.id, since, {
                signal: controller.signal
            })

            if (!mountedRef.current) {
                return
            }

            const incomingBalls = Array.isArray(replay?.balls) ? replay.balls : []
            const maxBallSeq = incomingBalls.reduce(
                (max, item) => Math.max(max, item.seq || 0),
                0
            )
            const newestSeenSeq = Math.max(targetMatch.latest_seq || 0, maxBallSeq)

            if (newestSeenSeq > latestSeqRef.current) {
                latestSeqRef.current = newestSeenSeq
            }

            if (incomingBalls.length > 0) {
                setBalls(prev => mergeDeliveries(prev, incomingBalls))
            }

            // Re-fetch match snapshot if balls arrived between GET /matches and GET /balls
            let resolvedMatch = targetMatch
            if (maxBallSeq > (targetMatch.latest_seq || 0)) {
                const refreshed = await getMatches({ signal: controller.signal })
                if (!mountedRef.current) {
                    return
                }
                const newer = Array.isArray(refreshed)
                    ? refreshed.find(item => item.id === targetMatch.id)
                    : null
                if (newer) {
                    resolvedMatch = newer
                }
            }

            if (isNewerMatchState(matchRef.current, resolvedMatch)) {
                matchRef.current = resolvedMatch
                setMatch(resolvedMatch)
            }

            failuresRef.current = 0
            setInitialError('')
            setSyncError('')
            setConnectionState('live')
            setLastSyncedAt(Date.now())
            setIsStale(false)
        } catch (error) {
            if (error?.name === 'AbortError' || !mountedRef.current) {
                return
            }

            failuresRef.current += 1
            const message = error?.message || 'Unable to reach live match feed.'

            if (!matchRef.current) {
                setInitialError(message)
                setConnectionState('offline')
            } else {
                setSyncError(message)
                setConnectionState(failuresRef.current >= 3 ? 'offline' : 'reconnecting')
            }
        } finally {
            inFlightRef.current = false
            if (abortControllerRef.current === controller) {
                abortControllerRef.current = null
            }
            if (mountedRef.current && isInitial) {
                setLoading(false)
            }
        }
    }, [matchId])

    useEffect(() => {
        mountedRef.current = true
        let cancelled = false

        function scheduleNextPoll() {
            if (cancelled) {
                return
            }

            const delay = failuresRef.current === 0
                ? POLL_INTERVAL_MS
                : Math.min(
                    MAX_BACKOFF_MS,
                    POLL_INTERVAL_MS * (2 ** Math.min(failuresRef.current - 1, 2))
                )

            timerRef.current = setTimeout(async () => {
                if (cancelled) {
                    return
                }
                await syncMatchState({ isInitial: false })
                scheduleNextPoll()
            }, delay)
        }

        async function start() {
            setLoading(true)
            setConnectionState('connecting')
            await syncMatchState({ isInitial: true })
            scheduleNextPoll()
        }

        start()

        return () => {
            cancelled = true
            mountedRef.current = false
            if (timerRef.current) {
                clearTimeout(timerRef.current)
                timerRef.current = null
            }
            if (abortControllerRef.current) {
                abortControllerRef.current.abort()
                abortControllerRef.current = null
            }
        }
    }, [syncMatchState])

    // Mark data stale if no successful sync has occurred within STALE_THRESHOLD_MS
    useEffect(() => {
        if (!lastSyncedAt || !match) {
            return
        }

        const intervalId = setInterval(() => {
            const elapsed = Date.now() - lastSyncedAt
            setIsStale(elapsed > STALE_THRESHOLD_MS)
        }, 2000)

        return () => clearInterval(intervalId)
    }, [lastSyncedAt, match])

    const retry = useCallback(async () => {
        failuresRef.current = 0
        setSyncError('')
        setConnectionState(matchRef.current ? 'reconnecting' : 'connecting')
        await syncMatchState({ isInitial: !matchRef.current })
    }, [syncMatchState])

    const triggerSimulate = useCallback(async token => {
        const activeMatchId = matchRef.current?.id || matchId
        if (!token) {
            setSessionExpired(true)
            setSimulateError('Your session has expired. Please sign in again.')
            return
        }

        setSimulating(true)
        setSimulateError('')

        try {
            const eventPayload = await simulateDelivery(activeMatchId, token)
            if (!mountedRef.current) {
                return
            }
            applyIncomingEvent(eventPayload)
            setConnectionState('live')
            setLastSyncedAt(Date.now())
            setIsStale(false)
            setSyncError('')
            failuresRef.current = 0
        } catch (error) {
            if (!mountedRef.current) {
                return
            }

            if (error?.status === 401) {
                setSessionExpired(true)
                setSimulateError('Your session has expired. Please sign in again.')
            } else if (error?.status === 403) {
                setSimulateError('Administrator access is required to simulate deliveries.')
            } else if (error?.status === 503) {
                setSimulateError('Simulator is temporarily busy. Please retry.')
            } else {
                setSimulateError(error?.message || 'Unable to simulate delivery.')
            }
        } finally {
            if (mountedRef.current) {
                setSimulating(false)
            }
        }
    }, [applyIncomingEvent, matchId])

    return {
        match,
        balls,
        loading,
        initialError,
        syncError,
        connectionState,
        lastSyncedAt,
        isStale,
        simulating,
        simulateError,
        sessionExpired,
        retry,
        triggerSimulate,
        applyIncomingEvent
    }
}
