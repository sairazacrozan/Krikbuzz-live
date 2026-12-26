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

export function isValidBallRecord(ball) {
    return Boolean(
        ball &&
        typeof ball === 'object' &&
        typeof ball.match_id === 'string' &&
        ball.match_id.length > 0 &&
        Number.isInteger(ball.seq) &&
        ball.seq >= 1 &&
        Number.isInteger(ball.innings) &&
        typeof ball.score_runs === 'number' &&
        typeof ball.score_wickets === 'number' &&
        typeof ball.score_legal_balls === 'number'
    )
}

export function normalizeIncomingDeliveryEvent(payload) {
    if (!payload || typeof payload !== 'object') {
        return null
    }

    if (payload.type === 'heartbeat') {
        return { kind: 'heartbeat' }
    }

    if (payload.type === 'leaderboard_update') {
        return { kind: 'leaderboard_update', event: payload }
    }

    if (payload.type === 'sync_required') {
        return {
            kind: 'sync_required',
            match_id: payload.match_id || null,
            reason: payload.reason || 'reconnect'
        }
    }

    if (
        payload.type === 'chat_message' &&
        typeof payload.match_id === 'string' &&
        payload.message &&
        typeof payload.message === 'object' &&
        Number.isInteger(payload.message.id) &&
        typeof payload.message.text === 'string'
    ) {
        return {
            kind: 'chat_message',
            match_id: payload.match_id,
            message: payload.message
        }
    }

    if (
        payload.type === 'commentary_update' &&
        typeof payload.match_id === 'string' &&
        Number.isInteger(payload.seq) &&
        typeof payload.commentary === 'string'
    ) {
        return {
            kind: 'commentary_update',
            event: payload
        }
    }

    if (
        payload.type === 'innings_summary' &&
        typeof payload.match_id === 'string' &&
        typeof payload.summary === 'string'
    ) {
        return {
            kind: 'innings_summary',
            event: payload
        }
    }

    if (payload.type === 'error') {
        return {
            kind: 'error',
            detail: typeof payload.detail === 'string' && payload.detail.trim()
                ? payload.detail
                : 'Live stream error.'
        }
    }

    // Current REST simulation envelope: { event: "delivery", started_new_cycle, ball, match }
    if (payload.event === 'delivery' && isValidBallRecord(payload.ball)) {
        return {
            kind: 'ball',
            seq: payload.ball.seq,
            ball: payload.ball,
            match: payload.match || null
        }
    }

    // Phase 4 WebSocket contract: { type: "ball", seq: number, ..., match? }
    if (payload.type === 'ball' && Number.isInteger(payload.seq)) {
        const candidateBall = payload.ball
            ? { ...payload.ball, seq: payload.seq }
            : { ...payload, seq: payload.seq }
        delete candidateBall.type
        delete candidateBall.match

        if (!isValidBallRecord(candidateBall)) {
            return null
        }

        return {
            kind: 'ball',
            seq: payload.seq,
            ball: candidateBall,
            match: payload.match || null
        }
    }

    return null
}

export function isNewerMatchState(currentMatch, candidateMatch) {
    if (!candidateMatch || typeof candidateMatch !== 'object') {
        return false
    }

    if (!currentMatch) {
        return true
    }

    if (candidateMatch.match_cycle_id !== currentMatch.match_cycle_id) {
        return candidateMatch.match_cycle_id > currentMatch.match_cycle_id
    }

    if (candidateMatch.latest_seq !== currentMatch.latest_seq) {
        return candidateMatch.latest_seq > currentMatch.latest_seq
    }

    if (candidateMatch.updated_at && currentMatch.updated_at) {
        return candidateMatch.updated_at >= currentMatch.updated_at
    }

    return true
}

export function advanceContiguousSeq(currentContiguousSeq, sortedBalls) {
    let cursor = Math.max(0, Number(currentContiguousSeq) || 0)

    for (const ball of sortedBalls) {
        if (!ball || !Number.isInteger(ball.seq)) {
            continue
        }
        if (ball.seq === cursor + 1) {
            cursor = ball.seq
        } else if (ball.seq > cursor + 1) {
            break
        }
    }

    return cursor
}

function toWebSocketBase(rawUrl) {
    const trimmed = String(rawUrl || '').trim().replace(/\/+$/, '')
    if (!trimmed) {
        return ''
    }

    if (trimmed.startsWith('https://')) {
        return `wss://${trimmed.slice('https://'.length)}`
    }

    if (trimmed.startsWith('http://')) {
        return `ws://${trimmed.slice('http://'.length)}`
    }

    if (trimmed.startsWith('wss://') || trimmed.startsWith('ws://')) {
        return trimmed
    }

    return ''
}

export function buildMatchWebSocketUrl(
    matchId = 'demo',
    since = 0,
    env = import.meta.env || {},
    locationObj = globalThis.window?.location
) {
    let wsBase = toWebSocketBase(env?.VITE_WS_URL)

    if (!wsBase) {
        wsBase = toWebSocketBase(env?.VITE_API_URL)
    }

    if (!wsBase && locationObj?.host) {
        const protocol = locationObj.protocol === 'https:' ? 'wss:' : 'ws:'
        wsBase = `${protocol}//${locationObj.host}`
    }

    const safeSince = Math.max(0, Number.isInteger(since) ? since : 0)
    const params = new URLSearchParams({
        matchId: String(matchId),
        since: String(safeSince)
    })

    return `${wsBase}/ws?${params.toString()}`
}

export function calculateReconnectDelayMs(attempt, randomFn = Math.random) {
    const safeAttempt = Math.max(0, Math.floor(Number(attempt) || 0))
    const baseDelay = Math.min(15000, 1000 * (2 ** Math.min(safeAttempt, 4)))
    const jitterMultiplier = 0.8 + randomFn() * 0.4
    return Math.min(15000, Math.max(500, Math.round(baseDelay * jitterMultiplier)))
}

export function toDisplayOverNumber(zeroBasedOver) {
    if (!Number.isInteger(zeroBasedOver) || zeroBasedOver < 0) {
        return 1
    }
    return zeroBasedOver + 1
}

export function getPredictionStatusMeta(prediction) {
    if (!prediction || typeof prediction !== 'object') {
        return { key: 'pending', label: 'Pending', variant: 'pending' }
    }

    if (prediction.status === 'void') {
        return { key: 'void', label: 'Void', variant: 'void' }
    }

    if (prediction.status === 'scored') {
        if (prediction.points_awarded === 10) {
            return { key: 'correct', label: 'Correct', variant: 'correct' }
        }
        if (prediction.points_awarded === 3) {
            return { key: 'adjacent', label: 'Adjacent', variant: 'adjacent' }
        }
        return { key: 'incorrect', label: 'Incorrect', variant: 'incorrect' }
    }

    return { key: 'pending', label: 'Pending', variant: 'pending' }
}

export function applyBallStartToEligibility(eligibility, ball) {
    if (!eligibility || !ball || typeof ball.over_number !== 'number') {
        return eligibility
    }

    if (
        ball.match_cycle_id !== eligibility.match_cycle_id ||
        ball.innings !== eligibility.current_innings
    ) {
        return eligibility
    }

    const startedSet = new Set(Array.isArray(eligibility.started_overs) ? eligibility.started_overs : [])
    startedSet.add(ball.over_number)

    const nextStarted = Array.from(startedSet).sort((a, b) => a - b)
    const nextAvailable = (Array.isArray(eligibility.available_overs) ? eligibility.available_overs : [])
        .filter(over => !startedSet.has(over))
    const nextOver = nextAvailable.length > 0 ? nextAvailable[0] : null
    const canPredict = eligibility.match_status !== 'completed' && nextOver !== null

    return {
        ...eligibility,
        started_overs: nextStarted,
        available_overs: nextAvailable,
        next_available_over: nextOver,
        can_predict: canPredict,
        reason: canPredict
            ? null
            : eligibility.reason || 'No open overs remaining in the current innings.'
    }
}

export function mergeChatMessages(existingMessages, incomingMessages, maxMessages = 200) {
    const byId = new Map()

    for (const msg of existingMessages || []) {
        if (msg && Number.isInteger(msg.id)) {
            byId.set(msg.id, msg)
        }
    }

    for (const msg of incomingMessages || []) {
        if (msg && Number.isInteger(msg.id)) {
            byId.set(msg.id, msg)
        }
    }

    const sorted = Array.from(byId.values()).sort((a, b) => a.id - b.id)
    if (sorted.length > maxMessages) {
        return sorted.slice(sorted.length - maxMessages)
    }

    return sorted
}

export function getInitials(displayName) {
    const cleaned = String(displayName || '').trim()
    if (!cleaned) {
        return 'F'
    }
    const parts = cleaned.split(/\s+/).filter(Boolean)
    if (parts.length >= 2) {
        return `${parts[0][0]}${parts[1][0]}`.toUpperCase()
    }
    return cleaned.slice(0, 2).toUpperCase()
}

export function applyCommentaryUpdateToBalls(existingBalls, updateEvent) {
    if (
        !Array.isArray(existingBalls) ||
        !updateEvent ||
        !Number.isInteger(updateEvent.seq) ||
        typeof updateEvent.commentary !== 'string'
    ) {
        return existingBalls
    }

    let changed = false
    const nextBalls = existingBalls.map(ball => {
        if (ball.match_id === updateEvent.match_id && ball.seq === updateEvent.seq) {
            changed = true
            return {
                ...ball,
                commentary: updateEvent.commentary,
                commentarySource: updateEvent.source === 'ai' ? 'ai' : 'fallback'
            }
        }
        return ball
    })

    return changed ? nextBalls : existingBalls
}
