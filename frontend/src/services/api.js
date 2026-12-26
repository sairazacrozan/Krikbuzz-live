const DEFAULT_DEV_API_URL = import.meta.env?.DEV ? 'http://127.0.0.1:8000' : ''
const API_URL = (
    import.meta.env?.VITE_API_URL || DEFAULT_DEV_API_URL
).replace(/\/+$/, '')

const REQUEST_TIMEOUT_MS = 15000

function extractErrorMessage(data, status) {
    if (typeof data?.detail === 'string' && data.detail.trim()) {
        return data.detail
    }

    if (Array.isArray(data?.detail) && data.detail.length > 0) {
        const firstMessage = data.detail
            .map(item => item?.msg)
            .find(msg => typeof msg === 'string' && msg.trim())

        if (firstMessage) {
            return firstMessage.replace(/^Value error,\s*/i, '')
        }
    }

    if (status >= 500) {
        return 'Server error. Please try again shortly.'
    }

    return 'Request failed. Check your input.'
}

export async function apiRequest(
    endpoint,
    options = {}
) {
    const {
        token,
        headers,
        signal: externalSignal,
        ...requestOptions
    } = options
    const controller = new AbortController()
    let timedOut = false

    const timeoutId = setTimeout(() => {
        timedOut = true
        controller.abort()
    }, REQUEST_TIMEOUT_MS)

    function handleExternalAbort() {
        controller.abort()
    }

    if (externalSignal) {
        if (externalSignal.aborted) {
            clearTimeout(timeoutId)
            const abortError = new Error('Request cancelled')
            abortError.name = 'AbortError'
            throw abortError
        }
        externalSignal.addEventListener('abort', handleExternalAbort, { once: true })
    }

    let response

    try {
        response = await fetch(`${API_URL}${endpoint}`, {
            ...requestOptions,
            signal: controller.signal,

            headers: {
                'Content-Type': 'application/json',

                ...(token
                    ? { Authorization: `Bearer ${token}` }
                    : {}),

                ...headers
            }
        })
    } catch (error) {
        if (error?.name === 'AbortError') {
            if (!timedOut && externalSignal?.aborted) {
                const cancelledError = new Error('Request cancelled')
                cancelledError.name = 'AbortError'
                throw cancelledError
            }

            throw new Error('Request timed out. Please try again.')
        }

        throw new Error(
            'Unable to reach the server. Please check your connection and try again.'
        )
    } finally {
        clearTimeout(timeoutId)
        if (externalSignal) {
            externalSignal.removeEventListener('abort', handleExternalAbort)
        }
    }

    const rawText = await response.text()
    let data = null

    if (rawText) {
        try {
            data = JSON.parse(rawText)
        } catch {
            data = null
        }
    }

    if (!response.ok) {
        const error = new Error(
            extractErrorMessage(data, response.status)
        )
        error.status = response.status
        const retryAfterRaw = response.headers?.get?.('Retry-After')
        if (retryAfterRaw && /^\d+$/.test(retryAfterRaw.trim())) {
            error.retryAfter = Number(retryAfterRaw.trim())
        }

        throw error
    }

    return data
}

export function checkHealth(options = {}) {
    return apiRequest('/api/health', options)
}

export function signup(credentials) {
    return apiRequest('/api/auth/signup', {
        method: 'POST',
        body: JSON.stringify(credentials)
    })
}

export function login(credentials) {
    return apiRequest('/api/auth/login', {
        method: 'POST',
        body: JSON.stringify(credentials)
    })
}

export function getProfile(token) {
    return apiRequest('/api/auth/me', {
        token
    })
}

export function checkAdmin(token) {
    return apiRequest('/api/auth/admin-check', {
        token
    })
}

export function getMatches(options = {}) {
    return apiRequest('/api/matches', options)
}

export function getMatchBalls(matchId, since = 0, options = {}) {
    const safeMatchId = encodeURIComponent(matchId)
    const safeSince = Math.max(0, Number(since) || 0)
    return apiRequest(`/api/matches/${safeMatchId}/balls?since=${safeSince}`, options)
}

export function simulateDelivery(matchId, token) {
    const safeMatchId = encodeURIComponent(matchId)
    return apiRequest(`/api/matches/${safeMatchId}/simulate`, {
        method: 'POST',
        token
    })
}

export function submitPrediction(matchId, payload, token, options = {}) {
    const safeMatchId = encodeURIComponent(matchId)
    return apiRequest(`/api/matches/${safeMatchId}/predictions`, {
        method: 'POST',
        token,
        body: JSON.stringify({
            innings: payload.innings,
            over: payload.over,
            bucket: payload.bucket
        }),
        ...options
    })
}

export function getMyPredictions(matchId, token, { matchCycleId, ...options } = {}) {
    const safeMatchId = encodeURIComponent(matchId)
    const params = new URLSearchParams()
    if (matchCycleId != null) {
        params.set('match_cycle_id', String(matchCycleId))
    }
    const query = params.toString()
    return apiRequest(
        `/api/matches/${safeMatchId}/predictions${query ? `?${query}` : ''}`,
        {
            token,
            ...options
        }
    )
}

export function getPredictionEligibility(matchId, token, options = {}) {
    const safeMatchId = encodeURIComponent(matchId)
    return apiRequest(`/api/matches/${safeMatchId}/predictions/eligibility`, {
        token,
        ...options
    })
}

export function getMatchLeaderboard(
    matchId,
    { matchCycleId, page = 1, pageSize = 20, ...options } = {}
) {
    const safeMatchId = encodeURIComponent(matchId)
    const params = new URLSearchParams({
        page: String(Math.max(1, Number(page) || 1)),
        page_size: String(Math.min(100, Math.max(1, Number(pageSize) || 20)))
    })
    if (matchCycleId != null) {
        params.set('match_cycle_id', String(matchCycleId))
    }
    return apiRequest(`/api/matches/${safeMatchId}/leaderboard?${params.toString()}`, options)
}

export function getPersonalLeaderboardStats(matchId, token, { matchCycleId, ...options } = {}) {
    const safeMatchId = encodeURIComponent(matchId)
    const params = new URLSearchParams()
    if (matchCycleId != null) {
        params.set('match_cycle_id', String(matchCycleId))
    }
    const query = params.toString()
    return apiRequest(
        `/api/matches/${safeMatchId}/leaderboard/me${query ? `?${query}` : ''}`,
        {
            token,
            ...options
        }
    )
}

export function getChatMessages(
    matchId,
    { limit = 50, beforeId, afterId, ...options } = {}
) {
    const safeMatchId = encodeURIComponent(matchId)
    const params = new URLSearchParams({
        limit: String(Math.min(100, Math.max(1, Number(limit) || 50)))
    })
    if (beforeId != null) {
        params.set('before_id', String(beforeId))
    }
    if (afterId != null) {
        params.set('after_id', String(afterId))
    }
    return apiRequest(`/api/matches/${safeMatchId}/chat?${params.toString()}`, options)
}

export function sendChatMessage(matchId, text, token, options = {}) {
    const safeMatchId = encodeURIComponent(matchId)
    return apiRequest(`/api/matches/${safeMatchId}/chat`, {
        method: 'POST',
        token,
        body: JSON.stringify({ text }),
        ...options
    })
}

export function askMatchQuestion(matchId, question, token, options = {}) {
    const safeMatchId = encodeURIComponent(matchId)
    return apiRequest(`/api/matches/${safeMatchId}/ask`, {
        method: 'POST',
        token,
        body: JSON.stringify({ question }),
        ...options
    })
}

export function getMatchSummary(
    matchId,
    { matchCycleId, innings, ...options } = {}
) {
    const safeMatchId = encodeURIComponent(matchId)
    const params = new URLSearchParams()
    if (matchCycleId != null) {
        params.set('match_cycle_id', String(matchCycleId))
    }
    if (innings != null) {
        params.set('innings', String(innings))
    }
    const query = params.toString()
    return apiRequest(
        `/api/matches/${safeMatchId}/summary${query ? `?${query}` : ''}`,
        options
    )
}
