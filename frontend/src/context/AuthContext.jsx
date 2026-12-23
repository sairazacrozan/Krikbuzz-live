
import {
    createContext,
    useContext,
    useEffect,
    useState
} from 'react'

import {
    login as loginRequest,
    signup as signupRequest,
    getProfile
} from '../services/api'

const AuthContext = createContext(null)

const TOKEN_KEY = 'krikbuzz_access_token'

export function AuthProvider({ children }) {
    const [user, setUser] = useState(null)

    const [token, setToken] = useState(
        () => sessionStorage.getItem(TOKEN_KEY)
    )

    const [loading, setLoading] = useState(true)

    useEffect(() => {
        let active = true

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
            } catch {
                if (active) {
                    sessionStorage.removeItem(TOKEN_KEY)
                    setToken(null)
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

export function useAuth() {
    const context = useContext(AuthContext)

    if (!context) {
        throw new Error(
            'useAuth must be used inside AuthProvider'
        )
    }

    return context
}
