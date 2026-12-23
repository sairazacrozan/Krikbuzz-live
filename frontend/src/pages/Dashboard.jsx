
import {
    Trophy,
    LogOut,
    ShieldCheck,
    Activity
} from 'lucide-react'

import { useAuth } from '../context/AuthContext'

export default function Dashboard() {
    const { user, logout } = useAuth()

    return (
        <div className="dashboard">
            <header className="dashboard-header">
                <div className="dashboard-brand">
                    <Trophy size={26} />
                    <h2>Krikbuzz Live</h2>
                </div>

                <button
                    className="logout-button"
                    onClick={logout}
                >
                    <LogOut size={18} />
                    Logout
                </button>
            </header>

            <main className="dashboard-content">
                <div className="welcome-card">
                    <p className="muted">Welcome back</p>

                    <h1>{user.name}</h1>

                    <div className="role-label">
                        <ShieldCheck size={16} />

                        {user.role === 'admin'
                            ? 'Administrator'
                            : 'Cricket Fan'}
                    </div>
                </div>

                <section className="match-placeholder">
                    <Activity size={36} />

                    <h2>Live Match Centre</h2>

                    <p className="muted">
                        Match simulation will be available
                        in the next development phase.
                    </p>
                </section>
            </main>
        </div>
    )
}
