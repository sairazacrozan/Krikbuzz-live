
import { useState } from 'react'
import { Link, Navigate, useNavigate } from 'react-router-dom'

import {
    Trophy,
    Mail,
    Lock,
    User,
    Eye,
    EyeOff
} from 'lucide-react'

import { useAuth } from '../context/useAuth'

export default function AuthPage({ mode }) {
    const isSignup = mode === 'signup'

    const { user, loading, login, signup } = useAuth()

    const navigate = useNavigate()

    const [form, setForm] = useState({
        name: '',
        email: '',
        password: ''
    })

    const [showPassword, setShowPassword] = useState(false)

    const [submitting, setSubmitting] = useState(false)

    const [error, setError] = useState('')

    function handleChange(event) {
        const { name, value } = event.target

        setForm(previous => ({
            ...previous,
            [name]: value
        }))

        setError('')
    }

    async function handleSubmit(event) {
        event.preventDefault()

        if (submitting) {
            return
        }

        const trimmedEmail = form.email.trim()
        const trimmedName = form.name.trim()

        if (isSignup && trimmedName.length < 2) {
            setError('Full name must be at least 2 characters.')
            return
        }

        if (isSignup && !form.password.trim()) {
            setError('Password cannot be blank.')
            return
        }

        setSubmitting(true)
        setError('')

        try {
            if (isSignup) {
                await signup({
                    name: trimmedName,
                    email: trimmedEmail,
                    password: form.password
                })
            } else {
                await login({
                    email: trimmedEmail,
                    password: form.password
                })
            }

            navigate('/', { replace: true })
        } catch (error) {
            setError(error.message || 'Authentication failed')
        } finally {
            setSubmitting(false)
        }
    }

    if (loading) {
        return (
            <div
                className="loading-screen"
                role="status"
                aria-live="polite"
            >
                Loading Krikbuzz Live...
            </div>
        )
    }

    if (user) {
        return <Navigate to="/" replace />
    }

    return (
        <main className="auth-page">
            <div className="brand">
                <Trophy size={36} aria-hidden="true" />
                <h1>Krikbuzz Live</h1>
            </div>

            <p className="brand-description">
                Your ultimate live cricket experience
            </p>

            <section className="auth-card">
                <h2>
                    {isSignup ? 'Create account' : 'Welcome back'}
                </h2>

                <p className="muted">
                    {isSignup
                        ? 'Join the cricket community'
                        : 'Sign in to join the action'}
                </p>

                <form onSubmit={handleSubmit}>
                    {isSignup && (
                        <div className="field">
                            <label htmlFor="name">Full name</label>

                            <div className="input-wrapper">
                                <User size={18} aria-hidden="true" />

                                <input
                                    id="name"
                                    name="name"
                                    type="text"
                                    value={form.name}
                                    onChange={handleChange}
                                    placeholder="Your name"
                                    autoComplete="name"
                                    minLength={2}
                                    maxLength={100}
                                    required
                                />
                            </div>
                        </div>
                    )}

                    <div className="field">
                        <label htmlFor="email">Email address</label>

                        <div className="input-wrapper">
                            <Mail size={18} aria-hidden="true" />

                            <input
                                id="email"
                                name="email"
                                type="email"
                                value={form.email}
                                onChange={handleChange}
                                placeholder="fan@example.com"
                                autoComplete="email"
                                maxLength={255}
                                required
                            />
                        </div>
                    </div>

                    <div className="field">
                        <label htmlFor="password">Password</label>

                        <div className="input-wrapper">
                            <Lock size={18} aria-hidden="true" />

                            <input
                                id="password"
                                name="password"
                                type={showPassword ? 'text' : 'password'}
                                value={form.password}
                                onChange={handleChange}
                                placeholder="Enter your password"
                                autoComplete={
                                    isSignup ? 'new-password' : 'current-password'
                                }
                                minLength={isSignup ? 8 : 1}
                                maxLength={128}
                                aria-describedby={
                                    error ? 'auth-error' : undefined
                                }
                                required
                            />

                            <button
                                type="button"
                                className="icon-button"
                                aria-label={
                                    showPassword
                                        ? 'Hide password'
                                        : 'Show password'
                                }
                                aria-pressed={showPassword}
                                onClick={() => setShowPassword(!showPassword)}
                            >
                                {showPassword
                                    ? <EyeOff size={18} aria-hidden="true" />
                                    : <Eye size={18} aria-hidden="true" />}
                            </button>
                        </div>
                    </div>

                    {error && (
                        <div
                            id="auth-error"
                            className="error-message"
                            role="alert"
                        >
                            {error}
                        </div>
                    )}

                    <button
                        type="submit"
                        className="primary-button"
                        disabled={submitting}
                        aria-busy={submitting}
                    >
                        {submitting
                            ? 'Please wait...'
                            : isSignup
                                ? 'Create account'
                                : 'Sign in'}
                    </button>
                </form>

                <p className="auth-switch">
                    {isSignup
                        ? 'Already have an account? '
                        : 'New to Krikbuzz? '}

                    <Link to={isSignup ? '/login' : '/signup'}>
                        {isSignup ? 'Sign in' : 'Create account'}
                    </Link>
                </p>
            </section>

            <footer className="auth-footer">
                Live scores · Predictions · AI insights
            </footer>
        </main>
    )
}
