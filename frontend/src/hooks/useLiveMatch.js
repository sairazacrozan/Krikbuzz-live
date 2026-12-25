import { useCallback, useEffect, useRef, useState } from 'react'

import { createLiveMatchController } from './liveMatchController'

const INITIAL_STATE = {
    match: null,
    balls: [],
    latestBall: null,
    leaderboardInvalidation: null,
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

export function useLiveMatch(matchId = 'demo') {
    const [state, setState] = useState(INITIAL_STATE)
    const controllerRef = useRef(null)

    useEffect(() => {
        const controller = createLiveMatchController({
            matchId,
            onStateChange: setState
        })
        controllerRef.current = controller
        controller.start()

        return () => {
            controller.dispose()
            if (controllerRef.current === controller) {
                controllerRef.current = null
            }
        }
    }, [matchId])

    const retry = useCallback(() => {
        return controllerRef.current?.retry()
    }, [])

    const triggerSimulate = useCallback(token => {
        return controllerRef.current?.triggerSimulate(token)
    }, [])

    const applyIncomingEvent = useCallback(payload => {
        return controllerRef.current?.handleIncomingEvent(payload)
    }, [])

    return {
        ...state,
        retry,
        triggerSimulate,
        applyIncomingEvent
    }
}
