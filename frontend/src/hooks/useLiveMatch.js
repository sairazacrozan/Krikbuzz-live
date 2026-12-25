import { useCallback, useEffect, useRef, useState } from 'react'

import { createLiveMatchController } from './liveMatchController'

const INITIAL_STATE = {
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

export function useLiveMatch(matchId = 'demo') {
    const [state, setState] = useState(INITIAL_STATE)
    const controllerRef = useRef(null)
    const pendingChatListenersRef = useRef(new Set())

    useEffect(() => {
        const controller = createLiveMatchController({
            matchId,
            onStateChange: setState
        })
        controllerRef.current = controller
        const unsubscribers = Array.from(pendingChatListenersRef.current).map(listener =>
            controller.subscribeChatMessages(listener)
        )
        controller.start()

        return () => {
            for (const unsub of unsubscribers) {
                unsub()
            }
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

    const subscribeChatMessages = useCallback(listener => {
        pendingChatListenersRef.current.add(listener)
        const controllerUnsub = controllerRef.current?.subscribeChatMessages(listener)
        return () => {
            pendingChatListenersRef.current.delete(listener)
            controllerUnsub?.()
        }
    }, [])

    return {
        ...state,
        retry,
        triggerSimulate,
        applyIncomingEvent,
        subscribeChatMessages
    }
}
