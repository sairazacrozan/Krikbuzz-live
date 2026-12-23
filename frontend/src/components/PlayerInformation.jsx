import { CircleDot, UserCheck } from 'lucide-react'

export default function PlayerInformation({ match }) {
    return (
        <div className="player-info-grid" aria-label="Active batters and bowler">
            <div className="player-card player-card--striker">
                <div className="player-role-label">
                    <CircleDot size={13} aria-hidden="true" />
                    <span>Striker</span>
                </div>
                <p className="player-name">
                    {match.striker_name || 'Not assigned'}
                    {match.striker_name ? ' *' : ''}
                </p>
            </div>

            <div className="player-card">
                <div className="player-role-label">
                    <UserCheck size={13} aria-hidden="true" />
                    <span>Non-Striker</span>
                </div>
                <p className="player-name">
                    {match.non_striker_name || 'Not assigned'}
                </p>
            </div>

            <div className="player-card">
                <div className="player-role-label">
                    <span>Current Bowler</span>
                </div>
                <p className="player-name">
                    {match.current_bowler_name || 'Not assigned'}
                </p>
            </div>
        </div>
    )
}
