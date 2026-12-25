import assert from 'node:assert/strict'
import test from 'node:test'

import {
    advanceContiguousSeq,
    applyBallStartToEligibility,
    applyCommentaryUpdateToBalls,
    buildMatchWebSocketUrl,
    calculateReconnectDelayMs,
    formatBallDescription,
    getChaseSummary,
    getDeliveryBadge,
    getInitials,
    getPredictionStatusMeta,
    isNewerMatchState,
    mergeChatMessages,
    mergeDeliveries,
    normalizeIncomingDeliveryEvent,
    toDisplayOverNumber
} from './cricket.js'

test('getDeliveryBadge maps all cricket outcomes accurately', () => {
    assert.equal(getDeliveryBadge({ runs_off_bat: 0, total_runs: 0 }).label, '0')
    assert.equal(getDeliveryBadge({ runs_off_bat: 1, total_runs: 1 }).label, '1')
    assert.equal(getDeliveryBadge({ runs_off_bat: 2, total_runs: 2 }).label, '2')
    assert.equal(getDeliveryBadge({ runs_off_bat: 3, total_runs: 3 }).label, '3')
    assert.equal(getDeliveryBadge({ runs_off_bat: 4, total_runs: 4 }).label, '4')
    assert.equal(getDeliveryBadge({ runs_off_bat: 6, total_runs: 6 }).label, '6')
    assert.equal(getDeliveryBadge({ is_wicket: true, wicket_type: 'bowled' }).label, 'W')
    assert.equal(getDeliveryBadge({ extra_type: 'wide', extra_runs: 1 }).label, 'Wd')
    assert.equal(getDeliveryBadge({ extra_type: 'no_ball', extra_runs: 1, runs_off_bat: 4, total_runs: 5 }).label, 'Nb')
    assert.equal(getDeliveryBadge({ extra_type: 'bye', extra_runs: 1 }).label, 'B')
    assert.equal(getDeliveryBadge({ extra_type: 'leg_bye', extra_runs: 2 }).label, 'Lb')
})

test('formatBallDescription generates factual non-AI descriptions and prefers commentary', () => {
    const custom = formatBallDescription({
        batter: 'Aarav Sharma',
        bowler: 'Deepak Chawla',
        commentary: 'Crisp cover drive through extra cover.'
    })
    assert.equal(custom, 'Crisp cover drive through extra cover.')

    const fourDesc = formatBallDescription({
        batter: 'Aarav Sharma',
        bowler: 'Deepak Chawla',
        runs_off_bat: 4,
        extra_runs: 0,
        total_runs: 4
    })
    assert.equal(fourDesc, 'Deepak Chawla to Aarav Sharma, FOUR runs.')
    assert.equal(fourDesc.toLowerCase().includes('ai'), false)
})

test('mergeDeliveries deduplicates by match_id and seq in ascending order', () => {
    const merged = mergeDeliveries(
        [
            { match_id: 'demo', seq: 2, total_runs: 1 },
            { match_id: 'demo', seq: 1, total_runs: 0 }
        ],
        [
            { match_id: 'demo', seq: 2, total_runs: 1 },
            { match_id: 'demo', seq: 3, total_runs: 4 }
        ]
    )
    assert.deepEqual(merged.map(b => b.seq), [1, 2, 3])
})

test('normalizeIncomingDeliveryEvent handles REST, WS ball, heartbeat, error, and malformed payloads', () => {
    const validFields = {
        match_id: 'demo',
        innings: 1,
        score_runs: 10,
        score_wickets: 0,
        score_legal_balls: 4
    }

    const restEvent = normalizeIncomingDeliveryEvent({
        event: 'delivery',
        ball: { ...validFields, seq: 10, total_runs: 6 },
        match: { id: 'demo', latest_seq: 10 }
    })
    assert.equal(restEvent.kind, 'ball')
    assert.equal(restEvent.seq, 10)
    assert.equal(restEvent.ball.total_runs, 6)
    assert.equal(restEvent.match.latest_seq, 10)

    const wsEvent = normalizeIncomingDeliveryEvent({
        type: 'ball',
        seq: 11,
        ...validFields,
        total_runs: 1
    })
    assert.equal(wsEvent.kind, 'ball')
    assert.equal(wsEvent.seq, 11)
    assert.equal(wsEvent.ball.seq, 11)
    assert.equal(wsEvent.match, null)

    assert.deepEqual(normalizeIncomingDeliveryEvent({ type: 'heartbeat' }), { kind: 'heartbeat' })
    assert.deepEqual(
        normalizeIncomingDeliveryEvent({
            type: 'leaderboard_update',
            match_id: 'demo',
            match_cycle_id: 1,
            innings: 1,
            over_number: 5,
            delivery_seq: 42,
            predictions_scored: 25,
            predictions_voided: 0
        }),
        {
            kind: 'leaderboard_update',
            event: {
                type: 'leaderboard_update',
                match_id: 'demo',
                match_cycle_id: 1,
                innings: 1,
                over_number: 5,
                delivery_seq: 42,
                predictions_scored: 25,
                predictions_voided: 0
            }
        }
    )
    assert.deepEqual(
        normalizeIncomingDeliveryEvent({ type: 'error', detail: 'Match not found' }),
        { kind: 'error', detail: 'Match not found' }
    )
    assert.equal(normalizeIncomingDeliveryEvent({ type: 'ball', seq: 'bad' }), null)
    assert.equal(normalizeIncomingDeliveryEvent({ type: 'ball', seq: 1 }), null)
    assert.equal(normalizeIncomingDeliveryEvent(null), null)
})

test('buildMatchWebSocketUrl derives ws/wss from VITE_API_URL, VITE_WS_URL, or window.location', () => {
    assert.equal(
        buildMatchWebSocketUrl('demo', 0, { VITE_API_URL: 'http://127.0.0.1:8000' }),
        'ws://127.0.0.1:8000/ws?matchId=demo&since=0'
    )
    assert.equal(
        buildMatchWebSocketUrl('demo', 42, { VITE_API_URL: 'https://api.krikbuzz.live/' }),
        'wss://api.krikbuzz.live/ws?matchId=demo&since=42'
    )
    assert.equal(
        buildMatchWebSocketUrl('demo', 5, {
            VITE_API_URL: 'https://api.krikbuzz.live',
            VITE_WS_URL: 'wss://realtime.krikbuzz.live/'
        }),
        'wss://realtime.krikbuzz.live/ws?matchId=demo&since=5'
    )
    assert.equal(
        buildMatchWebSocketUrl('demo', 3, {}, { protocol: 'https:', host: 'krikbuzz.live' }),
        'wss://krikbuzz.live/ws?matchId=demo&since=3'
    )
})

test('calculateReconnectDelayMs applies exponential backoff capped at 15s with jitter', () => {
    assert.equal(calculateReconnectDelayMs(0, () => 0.5), 1000)
    assert.equal(calculateReconnectDelayMs(1, () => 0.5), 2000)
    assert.equal(calculateReconnectDelayMs(2, () => 0.5), 4000)
    assert.equal(calculateReconnectDelayMs(3, () => 0.5), 8000)
    assert.equal(calculateReconnectDelayMs(4, () => 0.5), 15000)
    assert.equal(calculateReconnectDelayMs(8, () => 1.0), 15000)
})

test('advanceContiguousSeq stops before missing gaps and isNewerMatchState rejects stale state', () => {
    assert.equal(
        advanceContiguousSeq(10, [{ seq: 11 }, { seq: 12 }, { seq: 14 }]),
        12
    )
    assert.equal(
        isNewerMatchState(
            { match_cycle_id: 1, latest_seq: 15 },
            { match_cycle_id: 1, latest_seq: 14 }
        ),
        false
    )
    assert.equal(
        isNewerMatchState(
            { match_cycle_id: 1, latest_seq: 15 },
            { match_cycle_id: 2, latest_seq: 15 }
        ),
        true
    )
})

test('getChaseSummary computes runs needed and legal balls remaining only during chase', () => {
    assert.equal(getChaseSummary({ current_innings: 1, target_score: null }), null)
    assert.deepEqual(
        getChaseSummary({
            current_innings: 2,
            target_score: 150,
            runs: 110,
            legal_balls: 90,
            status: 'live'
        }),
        { runsNeeded: 40, ballsRemaining: 30 }
    )
    assert.equal(
        getChaseSummary({
            current_innings: 2,
            target_score: 150,
            runs: 150,
            legal_balls: 110,
            status: 'completed'
        }),
        null
    )
})

test('prediction helpers map zero-based overs, status badges, and illegal-ball over start', () => {
    assert.equal(toDisplayOverNumber(0), 1)
    assert.equal(toDisplayOverNumber(19), 20)

    assert.deepEqual(getPredictionStatusMeta({ status: 'pending', points_awarded: null }), {
        key: 'pending',
        label: 'Pending',
        variant: 'pending'
    })
    assert.deepEqual(getPredictionStatusMeta({ status: 'scored', points_awarded: 10 }), {
        key: 'correct',
        label: 'Correct',
        variant: 'correct'
    })
    assert.deepEqual(getPredictionStatusMeta({ status: 'scored', points_awarded: 3 }), {
        key: 'adjacent',
        label: 'Adjacent',
        variant: 'adjacent'
    })
    assert.deepEqual(getPredictionStatusMeta({ status: 'scored', points_awarded: 0 }), {
        key: 'incorrect',
        label: 'Incorrect',
        variant: 'incorrect'
    })
    assert.deepEqual(getPredictionStatusMeta({ status: 'void', points_awarded: 0 }), {
        key: 'void',
        label: 'Void',
        variant: 'void'
    })

    const updated = applyBallStartToEligibility(
        {
            match_status: 'live',
            match_cycle_id: 1,
            current_innings: 1,
            started_overs: [0],
            available_overs: [1, 2],
            next_available_over: 1,
            can_predict: true,
            reason: null
        },
        {
            match_cycle_id: 1,
            innings: 1,
            over_number: 1,
            extra_type: 'no_ball',
            is_legal_delivery: false
        }
    )
    assert.deepEqual(updated.started_overs, [0, 1])
    assert.deepEqual(updated.available_overs, [2])
    assert.equal(updated.next_available_over, 2)
    assert.equal(updated.can_predict, true)
})

test('chat helpers handle chat_message normalization, ID deduplication, and initials', () => {
    const normalized = normalizeIncomingDeliveryEvent({
        type: 'chat_message',
        match_id: 'demo',
        message: { id: 5, user_id: 2, display_name: 'CricketKing', text: 'Sixer!', created_at: '2026-12-25T00:00:00Z' }
    })
    assert.equal(normalized.kind, 'chat_message')
    assert.equal(normalized.message.id, 5)

    const merged = mergeChatMessages(
        [{ id: 3, text: 'Three' }, { id: 1, text: 'One' }],
        [{ id: 2, text: 'Two' }, { id: 3, text: 'Three' }]
    )
    assert.deepEqual(merged.map(m => m.id), [1, 2, 3])
    assert.equal(getInitials('Alice Fan'), 'AF')
    assert.equal(getInitials('CricketKing'), 'CR')

    const commEvt = normalizeIncomingDeliveryEvent({
        type: 'commentary_update',
        match_id: 'demo',
        seq: 5,
        commentary: 'Lofted high over extra cover for six!',
        source: 'ai'
    })
    assert.equal(commEvt.kind, 'commentary_update')
    const updatedBalls = applyCommentaryUpdateToBalls(
        [{ match_id: 'demo', seq: 5, commentary: null }],
        commEvt.event
    )
    assert.equal(updatedBalls[0].commentary, 'Lofted high over extra cover for six!')
    assert.equal(updatedBalls[0].commentarySource, 'ai')

    const sumEvt = normalizeIncomingDeliveryEvent({
        type: 'innings_summary',
        match_id: 'demo',
        match_cycle_id: 1,
        innings: 1,
        summary: 'Strong first innings 168/5.',
        source: 'ai'
    })
    assert.equal(sumEvt.kind, 'innings_summary')
})
