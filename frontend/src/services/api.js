
const API_URL = import.meta.env.VITE_API_URL

export async function apiRequest(
    endpoint,
    options = {}
) {
    const { token, headers, ...requestOptions } = options

    const response = await fetch(`${API_URL}${endpoint}`, {
        ...requestOptions,

        headers: {
            'Content-Type': 'application/json',

            ...(token
                ? { Authorization: `Bearer ${token}` }
                : {}),

            ...headers
        }
    })

    const data = await response.json()

    if (!response.ok) {
        const message =
            typeof data.detail === 'string'
                ? data.detail
                : 'Request failed. Check your input.'

        const error = new Error(message)
        error.status = response.status

        throw error
    }

    return data
}

export function checkHealth() {
    return apiRequest('/api/health')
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
