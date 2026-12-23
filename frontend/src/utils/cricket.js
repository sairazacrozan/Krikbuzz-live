const MAX_T20_LEGAL_BALLS = 120

export function getDeliveryBadge(ball) {
    if (ball.is_wicket) {
        return {
            label: 'W',
            variant: 'wicket',
            ariaLabel: `Wicket, ${ball.wicket_type ? ball.wicket_type.replace('_', ' ') : 'out'}`
        }
    }

    if (ball.extra_type === 'wide') {
        return {
            label: 'Wd',
            variant: 'extra',
            ariaLabel: `Wide, ${ball.extra_runs} extra ${ball.extra_runs === 1 ? 'run' : 'runs'}`
        }
    }

    if (ball.extra_type === 'no_ball') {
        const suffix = ball.runs_off_bat > 0 ? ` plus ${ball.runs_off_bat} off bat` : ''
        return {
            label: 'Nb',
            variant: 'extra',
            ariaLabel: `No-ball${suffix}, ${ball.total_runs} total ${ball.total_runs === 1 ? 'run' : 'runs'}`
        }
    }

    if (ball.extra_type === 'bye') {
        return {
            label: 'B',
            variant: 'extra',
            ariaLabel: `Bye, ${ball.extra_runs} ${ball.extra_runs === 1 ? 'run' : 'runs'}`
        }
    }

    if (ball.extra_type === 'leg_bye') {
        return {
            label: 'Lb',
            variant: 'extra',
            ariaLabel: `Leg-bye, ${ball.extra_runs} ${ball.extra_runs === 1 ? 'run' : 'runs'}`
        }
    }

    if (ball.runs_off_bat === 6) {
        return {
            label: '6',
            variant: 'six',
            ariaLabel: 'Six runs'
        }
    }

    if (ball.runs_off_bat === 4) {
        return {
            label: '4',
            variant: 'four',
            ariaLabel: 'Four runs'
        }
    }

    if (ball.runs_off_bat === 3) {
        return {
            label: '3',
            variant: 'run',
            ariaLabel: 'Three runs'
        }
    }

    if (ball.runs_off_bat === 2) {
        return {
            label: '2',
            variant: 'run',
            ariaLabel: 'Two runs'
        }
    }

    if (ball.runs_off_bat === 1) {
        return {
            label: '1',
            variant: 'run',
            ariaLabel: 'One run'
        }
    }

    return {
        label: '0',
        variant: 'dot',
        ariaLabel: 'Dot ball, no run'
    }
}

export function formatBallDescription(ball) {
    if (typeof ball.commentary === 'string' && ball.commentary.trim()) {
        return ball.commentary.trim()
    }

    const matchup = `${ball.bowler} to ${ball.batter}`

    if (ball.is_wicket) {
        const dismissal = ball.wicket_type
            ? ball.wicket_type.replace('_', ' ')
            : 'out'
        const victim = ball.dismissed_player || ball.batter
        return `${matchup}, WICKET! ${victim} (${dismissal}).`
    }

    if (ball.extra_type === 'wide') {
        const unit = ball.extra_runs === 1 ? 'run' : 'runs'
        return `${matchup}, wide ball, ${ball.extra_runs} extra ${unit}.`
    }

    if (ball.extra_type === 'no_ball') {
        const batPart = ball.runs_off_bat > 0
            ? `, ${ball.runs_off_bat} off the bat`
            : ''
        const totalUnit = ball.total_runs === 1 ? 'run' : 'runs'
        return `${matchup}, no-ball${batPart} (${ball.total_runs} ${totalUnit} added).`
    }

    if (ball.extra_type === 'bye') {
        const unit = ball.extra_runs === 1 ? 'bye' : 'byes'
        return `${matchup}, ${ball.extra_runs} ${unit}.`
    }

    if (ball.extra_type === 'leg_bye') {
        const unit = ball.extra_runs === 1 ? 'leg-bye' : 'leg-byes'
        return `${matchup}, ${ball.extra_runs} ${unit}.`
    }

    if (ball.runs_off_bat === 6) {
        return `${matchup}, SIX runs.`
    }

    if (ball.runs_off_bat === 4) {
        return `${matchup}, FOUR runs.`
    }

    if (ball.runs_off_bat === 0) {
        return `${matchup}, no run.`
    }

    const unit = ball.runs_off_bat === 1 ? 'run' : 'runs'
    return `${matchup}, ${ball.runs_off_bat} ${unit}.`
}

export function getChaseSummary(match) {
    if (
        !match ||
        match.current_innings !== 2 ||
        match.target_score == null ||
        match.status === 'completed'
    ) {
        return null
    }

    return {
        runsNeeded: Math.max(0, match.target_score - match.runs),
        ballsRemaining: Math.max(0, MAX_T20_LEGAL_BALLS - match.legal_balls)
    }
}

export function formatClockTime(isoTimestamp) {
    if (!isoTimestamp) {
        return '--:--:--'
    }

    const date = new Date(isoTimestamp)
    if (Number.isNaN(date.getTime())) {
        return '--:--:--'
    }

    return date.toLocaleTimeString([], {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
    })
}

export function getTeamFullName(match, shortCode) {
    if (!match || !shortCode) {
        return shortCode || ''
    }

    if (shortCode === match.team_a_short) {
        return match.team_a_name
    }

    if (shortCode === match.team_b_short) {
        return match.team_b_name
    }

    return shortCode
}

export function mergeDeliveries(existingBalls, incomingBalls, maxBalls = 60) {
    const byKey = new Map()

    for (const ball of existingBalls) {
        if (ball && typeof ball.seq === 'number') {
            byKey.set(`${ball.match_id}:${ball.seq}`, ball)
        }
    }

    for (const ball of incomingBalls) {
        if (ball && typeof ball.seq === 'number') {
            byKey.set(`${ball.match_id}:${ball.seq}`, ball)
        }
    }

    const sorted = Array.from(byKey.values()).sort((a, b) => a.seq - b.seq)
    if (sorted.length > maxBalls) {
        return sorted.slice(sorted.length - maxBalls)
    }

    return sorted
}

export function normalizeIncomingDeliveryEvent(payload) {
    if (!payload || typeof payload !== 'object') {
        return null
    }

    // Current REST contract: { event: "delivery", started_new_cycle, ball, match }
    if (payload.event === 'delivery' && payload.ball) {
        return {
            seq: Number(payload.ball.seq),
            ball: payload.ball,
            match: payload.match || null
        }
    }

    // Future Phase 4 WebSocket contract: { type: "ball", seq: number, ball?, match?, ... }
    if (payload.type === 'ball' && Number.isInteger(payload.seq)) {
        const ball = payload.ball
            ? { ...payload.ball, seq: payload.seq }
            : { ...payload, seq: payload.seq }

        return {
            seq: payload.seq,
            ball,
            match: payload.match || null
        }
    }

    return null
}
