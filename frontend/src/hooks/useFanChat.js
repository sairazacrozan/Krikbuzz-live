import { useCallback, useEffect, useRef, useState } from 'react'

import { createFanChatController } from './fanChatController'

const INITIAL_STATE = {
    messages: [],
    loadingHistory: true,
    loadingOlder: false,
    hasMoreOlder: false,
    historyError: '',
    sending: false,
    sendError: '',
    moderationReason: '',
    aiUnavailable: false,
    rateLimitSeconds: 0,
    authExpired: false,
    lastAnnouncement: ''
}

export function useFanChat({
    matchId = 'demo',
    token = null,
    replaySyncCount = 0,
    subscribeChatMessages
}) {
    const [state, setState] = useState(INITIAL_STATE)
    const controllerRef = useRef(null)
    const latestTokenRef = useRef(token)

    useEffect(() => {
        const controller = createFanChatController({
            matchId,
            token: latestTokenRef.current,
            onStateChange: setState
        })
        controllerRef.current = controller
        const unsub = subscribeChatMessages
            ? subscribeChatMessages(msg => controller.receiveWebSocketMessage(msg))
            : () => {}
        controller.start()

        return () => {
            unsub()
            controller.dispose()
            if (controllerRef.current === controller) {
                controllerRef.current = null
            }
        }
    }, [matchId, subscribeChatMessages])

    useEffect(() => {
        latestTokenRef.current = token
        controllerRef.current?.setToken(token)
    }, [token])

    useEffect(() => {
        controllerRef.current?.observeReplaySync(replaySyncCount)
    }, [replaySyncCount])

    const sendMessage = useCallback(text => {
        return controllerRef.current?.sendMessage(text)
    }, [])

    const loadOlderMessages = useCallback(() => {
        return controllerRef.current?.loadOlderMessages()
    }, [])

    const retryHistory = useCallback(() => {
        return controllerRef.current?.retryHistory()
    }, [])

    const clearSendError = useCallback(() => {
        controllerRef.current?.clearSendError()
    }, [])

    return {
        ...state,
        sendMessage,
        loadOlderMessages,
        retryHistory,
        clearSendError
    }
}
