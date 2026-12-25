import {
    getChatMessages as defaultGetChatMessages,
    sendChatMessage as defaultSendChatMessage
} from '../services/api.js'
import { mergeChatMessages } from '../utils/cricket.js'

const DEFAULT_HISTORY_LIMIT = 50
const MAX_LOCAL_MESSAGES = 200
const MAX_CHAT_LENGTH = 500

export function createFanChatController({
    matchId = 'demo',
    token = null,
    api = {
        getChatMessages: defaultGetChatMessages,
        sendChatMessage: defaultSendChatMessage
    },
    historyLimit = DEFAULT_HISTORY_LIMIT,
    maxMessages = MAX_LOCAL_MESSAGES,
    onStateChange
}) {
    const state = {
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

    let disposed = false
    let activeToken = token
    let recoveredCursorId = 0
    let lastHandledReplaySyncCount = 0
    let initialLoadCompleted = false
    let recoveryInFlight = false
    let rerunRecovery = false

    let bufferedWsMessages = []
    let historyController = null
    let olderController = null
    let recoveryController = null
    let rateLimitTimer = null

    function emit() {
        if (!disposed) {
            onStateChange({ ...state })
        }
    }

    function stopRateLimitTimer() {
        if (rateLimitTimer !== null) {
            clearInterval(rateLimitTimer)
            rateLimitTimer = null
        }
    }

    function startRateLimitCountdown(seconds) {
        stopRateLimitTimer()
        const safeSeconds = Math.max(1, Math.ceil(Number(seconds) || 1))
        state.rateLimitSeconds = safeSeconds
        emit()

        rateLimitTimer = setInterval(() => {
            if (disposed) {
                stopRateLimitTimer()
                return
            }
            if (state.rateLimitSeconds <= 1) {
                state.rateLimitSeconds = 0
                state.sendError = ''
                stopRateLimitTimer()
                emit()
                return
            }
            state.rateLimitSeconds -= 1
            emit()
        }, 1000)
    }

    async function recoverMissedMessages() {
        if (disposed) {
            return
        }
        if (recoveryInFlight) {
            rerunRecovery = true
            return
        }

        recoveryInFlight = true
        if (recoveryController) {
            recoveryController.abort()
        }
        const controller = new AbortController()
        recoveryController = controller

        try {
            const data = await api.getChatMessages(matchId, {
                limit: 100,
                ...(recoveredCursorId > 0 ? { afterId: recoveredCursorId } : {}),
                signal: controller.signal
            })
            if (disposed) {
                return
            }
            const fetched = Array.isArray(data?.messages) ? data.messages : []
            if (fetched.length > 0) {
                state.messages = mergeChatMessages(state.messages, fetched, maxMessages)
                const lastRecovered = fetched[fetched.length - 1]
                if (Number.isInteger(lastRecovered?.id)) {
                    recoveredCursorId = Math.max(recoveredCursorId, lastRecovered.id)
                }
                if (recoveredCursorId === 0 && typeof data?.has_more_older === 'boolean') {
                    state.hasMoreOlder = data.has_more_older
                }
                emit()
            }
        } catch (error) {
            if (error?.name === 'AbortError' || disposed) {
                return
            }
            // Non-fatal: keep existing messages and retry on next reconnect/refresh
        } finally {
            if (recoveryController === controller) {
                recoveryController = null
            }
            recoveryInFlight = false
            if (!disposed && rerunRecovery) {
                rerunRecovery = false
                void recoverMissedMessages()
            }
        }
    }

    async function loadInitialHistory() {
        if (disposed) {
            return
        }
        if (historyController) {
            historyController.abort()
        }
        const controller = new AbortController()
        historyController = controller

        state.loadingHistory = true
        state.historyError = ''
        emit()

        try {
            const data = await api.getChatMessages(matchId, {
                limit: historyLimit,
                signal: controller.signal
            })
            if (disposed) {
                return
            }

            const fetched = Array.isArray(data?.messages) ? data.messages : []
            const maxRestId = fetched.reduce(
                (max, item) => (Number.isInteger(item?.id) ? Math.max(max, item.id) : max),
                0
            )
            recoveredCursorId = Math.max(recoveredCursorId, maxRestId)

            const wsSnapshot = bufferedWsMessages
            bufferedWsMessages = []
            state.messages = mergeChatMessages(fetched, wsSnapshot, maxMessages)
            state.hasMoreOlder = Boolean(data?.has_more_older)
            state.historyError = ''
            initialLoadCompleted = true
            emit()

            // Reconcile if any WebSocket message arrived with ID > REST cursor during handoff
            const maxWsId = wsSnapshot.reduce(
                (max, item) => (Number.isInteger(item?.id) ? Math.max(max, item.id) : max),
                0
            )
            if (maxWsId > recoveredCursorId + 1) {
                await recoverMissedMessages()
            }
        } catch (error) {
            if (error?.name === 'AbortError' || disposed) {
                return
            }
            state.historyError = error?.message || 'Unable to load fan chat history.'
        } finally {
            if (historyController === controller) {
                historyController = null
            }
            if (!disposed) {
                state.loadingHistory = false
                emit()
            }
        }
    }

    async function loadOlderMessages() {
        if (disposed || state.loadingOlder || !state.hasMoreOlder || state.messages.length === 0) {
            return
        }

        const oldestId = state.messages[0]?.id
        if (!Number.isInteger(oldestId)) {
            return
        }

        if (olderController) {
            olderController.abort()
        }
        const controller = new AbortController()
        olderController = controller

        state.loadingOlder = true
        state.historyError = ''
        emit()

        try {
            const data = await api.getChatMessages(matchId, {
                limit: historyLimit,
                beforeId: oldestId,
                signal: controller.signal
            })
            if (disposed) {
                return
            }
            const older = Array.isArray(data?.messages) ? data.messages : []
            state.messages = mergeChatMessages(older, state.messages, maxMessages)
            state.hasMoreOlder = Boolean(data?.has_more_older)
            emit()
        } catch (error) {
            if (error?.name === 'AbortError' || disposed) {
                return
            }
            state.historyError = error?.message || 'Unable to load older messages.'
        } finally {
            if (olderController === controller) {
                olderController = null
            }
            if (!disposed) {
                state.loadingOlder = false
                emit()
            }
        }
    }

    function receiveWebSocketMessage(msg) {
        if (disposed || !msg || !Number.isInteger(msg.id)) {
            return
        }

        if (!initialLoadCompleted) {
            bufferedWsMessages = mergeChatMessages(bufferedWsMessages, [msg], maxMessages)
            return
        }

        const hadGap = msg.id > recoveredCursorId + 1
        const nextMessages = mergeChatMessages(state.messages, [msg], maxMessages)
        state.messages = nextMessages
        state.lastAnnouncement = `${msg.display_name || 'Fan'}: ${msg.text}`

        if (msg.id === recoveredCursorId + 1) {
            // Advance contiguous REST-verified cursor only when there is zero gap
            let cursor = recoveredCursorId
            for (const item of nextMessages) {
                if (item.id === cursor + 1) {
                    cursor = item.id
                } else if (item.id > cursor + 1) {
                    break
                }
            }
            recoveredCursorId = cursor
        }

        emit()

        if (hadGap) {
            void recoverMissedMessages()
        }
    }

    function observeReplaySync(replaySyncCount) {
        if (disposed) {
            return
        }
        if (typeof replaySyncCount === 'number' && replaySyncCount > lastHandledReplaySyncCount) {
            lastHandledReplaySyncCount = replaySyncCount
            void recoverMissedMessages()
        }
    }

    async function sendMessage(rawText) {
        if (disposed || state.sending) {
            return false
        }

        if (!activeToken) {
            state.authExpired = true
            state.sendError = 'Your session has expired. Please sign in again.'
            emit()
            return false
        }

        if (state.rateLimitSeconds > 0) {
            return false
        }

        const trimmed = String(rawText || '').trim()
        if (!trimmed) {
            state.sendError = 'Enter a message before sending.'
            emit()
            return false
        }
        if (trimmed.length > MAX_CHAT_LENGTH) {
            state.sendError = `Messages must be ${MAX_CHAT_LENGTH} characters or fewer.`
            emit()
            return false
        }

        state.sending = true
        state.sendError = ''
        state.moderationReason = ''
        state.aiUnavailable = false
        emit()

        try {
            const saved = await api.sendChatMessage(matchId, trimmed, activeToken)
            if (disposed) {
                return false
            }
            state.messages = mergeChatMessages(state.messages, [saved], maxMessages)
            if (saved?.id === recoveredCursorId + 1) {
                recoveredCursorId = saved.id
            } else if (Number.isInteger(saved?.id) && saved.id > recoveredCursorId + 1) {
                void recoverMissedMessages()
            }
            emit()
            return true
        } catch (error) {
            if (disposed) {
                return false
            }
            if (error?.status === 401) {
                state.authExpired = true
                state.sendError = 'Your session has expired. Please sign in again.'
            } else if (error?.status === 422) {
                state.moderationReason = error?.message || 'Message rejected by AI moderation.'
                state.sendError = state.moderationReason
            } else if (error?.status === 429) {
                startRateLimitCountdown(error?.retryAfter || 10)
                state.sendError = error?.message || 'Rate limit reached. Please wait a few seconds.'
            } else if (error?.status === 503) {
                state.aiUnavailable = true
                state.sendError = error?.message || 'AI moderation service is temporarily unavailable.'
            } else {
                state.sendError = error?.message || 'Unable to send message right now.'
            }
            return false
        } finally {
            if (!disposed) {
                state.sending = false
                emit()
            }
        }
    }

    function setToken(nextToken) {
        if (nextToken === activeToken || disposed) {
            return
        }
        activeToken = nextToken
        if (activeToken) {
            state.authExpired = false
            emit()
        }
    }

    function clearSendError() {
        if (state.sendError || state.moderationReason || state.aiUnavailable) {
            state.sendError = ''
            state.moderationReason = ''
            state.aiUnavailable = false
            emit()
        }
    }

    function start() {
        void loadInitialHistory()
    }

    function dispose() {
        disposed = true
        stopRateLimitTimer()
        if (historyController) {
            historyController.abort()
            historyController = null
        }
        if (olderController) {
            olderController.abort()
            olderController = null
        }
        if (recoveryController) {
            recoveryController.abort()
            recoveryController = null
        }
    }

    return {
        start,
        dispose,
        setToken,
        sendMessage,
        loadOlderMessages,
        retryHistory: loadInitialHistory,
        receiveWebSocketMessage,
        observeReplaySync,
        clearSendError,
        getSnapshot: () => ({ ...state }),
        getRecoveredCursorId: () => recoveredCursorId
    }
}
