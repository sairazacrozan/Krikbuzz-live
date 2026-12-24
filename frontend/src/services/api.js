const API_URL = (
    import.meta.env?.VITE_API_URL || 'http://127.0.0.1:8000'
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
