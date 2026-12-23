import assert from 'node:assert/strict'
import test from 'node:test'

import {
    formatBallDescription,
    getChaseSummary,
    getDeliveryBadge,
    mergeDeliveries,
    normalizeIncomingDeliveryEvent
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

test('normalizeIncomingDeliveryEvent supports REST and future Phase 4 WebSocket payloads', () => {
    const restEvent = normalizeIncomingDeliveryEvent({
        event: 'delivery',
        ball: { match_id: 'demo', seq: 10, total_runs: 6 },
        match: { id: 'demo', latest_seq: 10 }
    })
    assert.equal(restEvent.seq, 10)
    assert.equal(restEvent.ball.total_runs, 6)
    assert.equal(restEvent.match.latest_seq, 10)

    const wsEvent = normalizeIncomingDeliveryEvent({
        type: 'ball',
        seq: 11,
        match_id: 'demo',
        total_runs: 1
    })
    assert.equal(wsEvent.seq, 11)
    assert.equal(wsEvent.ball.seq, 11)
    assert.equal(wsEvent.ball.total_runs, 1)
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
