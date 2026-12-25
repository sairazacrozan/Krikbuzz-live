import { memo } from 'react'
import { Play, ShieldAlert } from 'lucide-react'

function AdminControls({
    isAdmin,
    simulating,
    simulateError,
    sessionExpired,
    onSimulate,
    onSignOut
}) {
    if (!isAdmin) {
        return null
    }

    return (
        <section className="card admin-panel" aria-label="Administrator simulation controls">
            <div className="admin-panel-header">
                <div>
                    <h2 className="section-title">Administrator Controls</h2>
                    <p className="section-caption">
                        Trigger an immediate delivery in the live demo match
                    </p>
                </div>

                <button
                    type="button"
                    className="primary-button admin-simulate-btn"
                    onClick={onSimulate}
                    disabled={simulating || sessionExpired}
                    aria-busy={simulating}
                >
                    <Play size={16} aria-hidden="true" />
                    <span>{simulating ? 'Simulating...' : 'Simulate Next Ball'}</span>
                </button>
            </div>

            {simulateError && (
                <div className="admin-error-box" role="alert">
                    <div className="admin-error-text">
                        <ShieldAlert size={16} aria-hidden="true" />
                        <span>{simulateError}</span>
                    </div>

                    {sessionExpired && (
                        <button
                            type="button"
                            className="secondary-button session-reauth-btn"
                            onClick={onSignOut}
                        >
                            Sign in again
                        </button>
                    )}
                </div>
            )}
        </section>
    )
}

export default memo(AdminControls)
