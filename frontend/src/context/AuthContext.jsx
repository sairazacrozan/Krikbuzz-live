import {
    useEffect,
    useRef,
    useState
} from 'react'

import {
    login as loginRequest,
    signup as signupRequest,
    getProfile
} from '../services/api'

import { AuthContext } from './useAuth'

const TOKEN_KEY = 'krikbuzz_access_token'

export function AuthProvider({ children }) {
    const [user, setUser] = useState(null)

    const [token, setToken] = useState(
        () => sessionStorage.getItem(TOKEN_KEY)
    )

    const [loading, setLoading] = useState(true)
    const skipTokenRef = useRef(null)

    useEffect(() => {
        let active = true

        if (token && skipTokenRef.current === token) {
            skipTokenRef.current = null
            setLoading(false)
            return
        }

        async function restoreSession() {
            if (!token) {
                if (active) {
                    setLoading(false)
                }

                return
            }

            try {
                const profile = await getProfile(token)

                if (active) {
                    setUser(profile)
                }
            } catch (error) {
                if (active) {
                    if (error?.status === 401 || error?.status === 403) {
                        sessionStorage.removeItem(TOKEN_KEY)
                        setToken(null)
                    }
                    setUser(null)
                }
            } finally {
                if (active) {
                    setLoading(false)
                }
            }
        }

        restoreSession()

        return () => {
            active = false
        }
    }, [token])

    function saveSession(data) {
        skipTokenRef.current = data.token
        sessionStorage.setItem(TOKEN_KEY, data.token)

        setUser(data.user)
        setToken(data.token)
    }

    async function login(credentials) {
        const data = await loginRequest(credentials)

        saveSession(data)

        return data
    }

    async function signup(credentials) {
        const data = await signupRequest(credentials)

        saveSession(data)

        return data
    }

    function logout() {
        skipTokenRef.current = null
        sessionStorage.removeItem(TOKEN_KEY)

        setToken(null)
        setUser(null)
    }

    return (
        <AuthContext.Provider
            value={{
                user,
                token,
                loading,
                login,
                signup,
                logout
            }}
        >
            {children}
        </AuthContext.Provider>
    )
}
