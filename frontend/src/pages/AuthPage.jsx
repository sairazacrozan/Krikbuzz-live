import { useState } from 'react'
import { Link, Navigate, useNavigate } from 'react-router-dom'

import {
    Mail,
    Lock,
    User,
    Eye,
    EyeOff
} from 'lucide-react'

import CricketBrandMark from '../components/CricketBrandMark'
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
            <div className="auth-clubhouse-shell">
                <aside className="auth-editorial-panel" aria-label="Krikbuzz Live Pavilion">
                    <div className="brand">
                        <CricketBrandMark size={40} variant="forest" />
                        <h1>Krikbuzz Live</h1>
                    </div>

                    <p className="brand-tagline">
                        Every ball. Every moment. The spirit of cricket.
                    </p>

                    <p className="brand-description">
                        Follow live simulated T20 scorecards, predict over outcomes, climb the honours board, join moderated fan discussion, and ask grounded questions about the match.
                    </p>

                    <div className="pitch-art-frame" aria-hidden="true">
                        <svg
                            className="pitch-art-svg"
                            viewBox="0 0 320 96"
                            fill="none"
                            xmlns="http://www.w3.org/2000/svg"
                        >
                            {/* Restrained editorial cricket oval & pitch line art */}
                            <ellipse cx="160" cy="48" rx="148" ry="40" stroke="#CEC5B2" strokeWidth="1.25" strokeDasharray="4 4" />
                            <ellipse cx="160" cy="48" rx="92" ry="26" stroke="#B59450" strokeWidth="1" opacity="0.7" />
                            <rect x="96" y="37" width="128" height="22" rx="2" fill="#EDE7DA" stroke="#B59450" strokeWidth="1.2" />
                            {/* Bowling & popping creases */}
                            <line x1="112" y1="34" x2="112" y2="62" stroke="#20543C" strokeWidth="1.3" />
                            <line x1="208" y1="34" x2="208" y2="62" stroke="#20543C" strokeWidth="1.3" />
                            <line x1="104" y1="40" x2="104" y2="56" stroke="#787467" strokeWidth="1.2" />
                            <line x1="216" y1="40" x2="216" y2="56" stroke="#787467" strokeWidth="1.2" />
                            <circle cx="176" cy="48" r="4" fill="#9F3934" />
                        </svg>
                    </div>
                </aside>

                <section className="auth-card" aria-label={isSignup ? 'Create account form' : 'Sign in form'}>
                    <h2>
                        {isSignup ? 'Join the Pavilion' : 'Member Sign In'}
                    </h2>

                    <p className="muted">
                        {isSignup
                            ? 'Create your fan account to enter the match centre'
                            : 'Sign in with your account to access live match tools'}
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
            </div>

            <footer className="auth-footer">
                Live scores · Over predictions · Honours board · AI-assisted match insights
            </footer>
        </main>
    )
}
